"""render：合成与导出。

读取（可能被用户改过的）口播稿和 EDL，用 FFmpeg 裁剪、拼接、可选烧字幕，
导出 output/rough_cut.mp4，并把文稿、字幕、决策表一起放进 output/。

改了文字后，render 前会重新估算这一段的时长；和画面差超过 redrift_threshold
就提示用户运行 autocut plan --only 段号 重排这一段。

依赖：config、paths、models、ingest、script、plan、ffmpeg。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .ffmpeg import SUBTITLE_FONT, ffmpeg_render_edl
from .ingest import ingest_proxy_map
from .models import Analysis, Edl, Script, models_load_json
from .paths import ProjectPaths
from .plan import plan_load, plan_validate
from .script import (
    script_apply_markdown,
    script_load,
    script_save,
    script_to_ass,
    script_to_markdown,
    script_to_srt,
)

ProgressFn = Callable[[str], None]


class RenderError(RuntimeError):
    """render 阶段的可读错误。"""


@dataclass(frozen=True)
class RenderResult:
    """一次出片的结果。"""

    video: str
    duration: float
    changed_segments: list[int]
    drifted_segments: list[int]
    warnings: list[str]


def render_load_inputs(project: ProjectPaths) -> tuple[Analysis, Script, Edl]:
    """读取 render 需要的三个文件。

    参数：
        project: 项目路径
    返回：(Analysis, Script, Edl)
    抛出：RenderError（缺哪一个就说缺哪一个，并提示先跑哪一步）
    """
    if not project.analysis_json.is_file():
        raise RenderError(
            f"缺少 {project.analysis_json}。Agent 模式请先写 analysis.json，"
            f"API 模式请运行：autocut analyze {project.root.name}"
        )
    analysis = models_load_json(Analysis, project.analysis_json)
    script = script_load(project)
    edl = plan_load(project)
    return analysis, script, edl


def render_sync_script_md(
    project: ProjectPaths,
    script: Script,
    cfg: Config,
) -> tuple[Script, list[int]]:
    """把用户在 review/script.md 里改过的文字回填进 Script。

    参数：
        project: 项目路径
        script:  work/script.json 的内容
        cfg:     全部配置
    返回：(回填并重算估时后的 Script, 文字有改动的段号)
    """
    if not project.review_script_md.is_file():
        return script, []

    md_text = project.review_script_md.read_text(encoding="utf-8")
    updated, changed = script_apply_markdown(script, md_text, cfg.script)
    if changed:
        # 回填结果立刻落盘，这样 plan --only 重排时读到的是最新文字
        script_save(updated, project.script_json)
    return updated, changed


def render_drifted_segments(script: Script, edl: Edl, cfg: Config) -> list[int]:
    """找出改稿后画面和朗读时长差太多的段号。

    参数：
        script: 回填后的口播稿
        edl:    剪辑决策表
        cfg:    全部配置
    返回：段号列表
    """
    drifted: list[int] = []
    for seg in script.segments:
        edl_seg = edl.segment_by_id(seg.seg_id)
        if edl_seg is None:
            drifted.append(seg.seg_id)
            continue
        if abs(edl_seg.duration() - seg.est_duration) > cfg.review.redrift_threshold:
            drifted.append(seg.seg_id)
    return drifted


def render_write_burn_subtitles(
    project: ProjectPaths,
    script: Script,
    edl: Edl,
    cfg: Config,
) -> "Path | None":
    """按配置写出要烧进画面的 ASS 字幕。

    样式写进 ASS 文件本身，而不是用 FFmpeg 的 force_style —— 后者的值里有逗号，
    在新版 filtergraph 解析器上会被当成滤镜分隔符。

    参数：
        project: 项目路径
        script:  口播稿
        edl:     剪辑决策表
        cfg:     全部配置
    返回：ASS 文件路径；配置成不烧字幕时返回 None
    """
    if cfg.render.subtitles != "burn":
        return None

    ass_path = project.cache / "subtitles.ass"
    ass_path.parent.mkdir(parents=True, exist_ok=True)
    ass_path.write_text(
        script_to_ass(
            script,
            edl,
            font=SUBTITLE_FONT,
            font_size=cfg.render.subtitle_font_size,
            margin_v=cfg.render.subtitle_margin_v,
            play_res_x=cfg.ingest.width,
            play_res_y=cfg.ingest.height,
        ),
        encoding="utf-8",
    )
    return ass_path


def render_run(
    project: ProjectPaths,
    cfg: Config,
    on_progress: ProgressFn | None = None,
    sync_script: bool = True,
    voice_paths: list[Path] | None = None,
) -> RenderResult:
    """出成片。

    参数：
        project:     项目路径
        cfg:         全部配置（subtitles 等可由命令行覆盖后传入）
        on_progress: 进度回调
        sync_script: 是否回填 review/script.md。两阶段流程里 pipeline 已经
                     在排片前回填过了，这里再做一次只是重复，传 False 跳过
        voice_paths: 按段落顺序排好的配音文件；给了就混进成片，原声压到它下面。
                     调用方要先用 voice 模块把画面按配音时长重排过
    返回：RenderResult
    抛出：RenderError、FFmpegError
    """
    project.make_dirs()
    analysis, script, edl = render_load_inputs(project)

    changed: list[int] = []
    if sync_script:
        if on_progress is not None:
            on_progress("回填 review/script.md 的改动")
        script, changed = render_sync_script_md(project, script, cfg)

    warnings: list[str] = []
    drifted = render_drifted_segments(script, edl, cfg)
    if drifted:
        segs = "、".join(str(s) for s in drifted)
        warnings.append(
            f"第 {segs} 段的文字和画面时长差超过 {cfg.review.redrift_threshold}s，"
            f"字幕会按画面时长排，建议运行："
            f"autocut plan {project.root.name} --only {drifted[0]} 重排"
        )

    issues = plan_validate(edl, script, analysis, cfg.plan)
    hard = [i for i in issues if i.rule in ("shot_exists", "seg_ids")]
    if hard:
        raise RenderError(
            "EDL 和素材对不上，先修好再出片：\n" + "\n".join(f"- {i}" for i in hard)
        )
    warnings += [str(i) for i in issues if i not in hard]

    if on_progress is not None:
        on_progress("生成字幕")
    # script.srt 无论烧不烧都输出，方便之后自己配音时对齐
    project.out_srt.parent.mkdir(parents=True, exist_ok=True)
    project.out_srt.write_text(script_to_srt(script, edl), encoding="utf-8")
    ass_path = render_write_burn_subtitles(project, script, edl, cfg)

    if on_progress is not None:
        voiced = f"，配音 {len(voice_paths)} 段" if voice_paths else ""
        on_progress(f"FFmpeg 出片（字幕：{cfg.render.subtitles}{voiced}）")
    ffmpeg_render_edl(
        edl=edl,
        proxy_of_shot=ingest_proxy_map(project, analysis),
        dst=project.out_video,
        cfg=cfg.render,
        ass_path=ass_path,
        voice_paths=voice_paths,
        ambient_duck=cfg.voice.ambient_duck,
    )

    if on_progress is not None:
        on_progress("导出文稿和决策表")
    project.out_script_md.write_text(
        script_to_markdown(script, analysis, edl), encoding="utf-8"
    )
    project.out_edl.write_text(
        edl.model_dump_json(indent=2, by_alias=True) + "\n", encoding="utf-8"
    )
    # work/script.json 也同步成最终版本，下次重跑从这里继续
    script_save(script, project.script_json)

    return RenderResult(
        video=str(project.out_video),
        duration=round(edl.duration(), 2),
        changed_segments=changed,
        drifted_segments=drifted,
        warnings=warnings,
    )
