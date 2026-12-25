"""pipeline：把六个步骤串起来。

Agent 模式下 Claude Code 自己按 CLAUDE.md 一步步调 CLI，用不到这里的 AI 部分；
API 模式下 `autocut run` 走的就是本模块。

两种模式共用 prepare（ingest + 本地分析）、review 和 render，
区别只在中间三步（看图、写稿、排片）由谁来填。

依赖：几乎所有模块；本模块是最上层的业务编排，cli 只负责调它。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .analyze import analyze_load_tasks, analyze_merge_ai, analyze_prepare
from .cache import cache_key, cache_read, cache_write
from .config import Config
from .ingest import ingest_load, ingest_run
from .llm import llm_get_provider
from .llm.base import ImagePart, LlmProvider, Usage
from .llm.usage import usage_append, usage_summary
from .models import (
    Analysis,
    Edl,
    IngestManifest,
    Script,
    ShotTask,
    models_dump_json,
    models_load_json,
)
from .paths import ProjectPaths
from .plan import (
    PlanIssue,
    plan_autofix,
    plan_context,
    plan_draft,
    plan_issues_text,
    plan_load,
    plan_save,
    plan_validate,
)
from .prompts import prompts_read, prompts_style, prompts_version
from .review import review_build
from .script import (
    script_check_duration,
    script_context,
    script_draft,
    script_footage_budget,
    script_load,
    script_normalize,
    script_save,
    script_to_markdown,
)

ProgressFn = Callable[[str], None]


class PipelineError(RuntimeError):
    """编排层的可读错误。"""


def _say(on_progress: ProgressFn | None, message: str) -> None:
    """发一条进度消息（没有回调就什么都不做）。"""
    if on_progress is not None:
        on_progress(message)


@dataclass
class RunResult:
    """一次 run 的结果。"""

    manifest: IngestManifest
    analysis: Analysis
    script: Script
    edl: Edl
    issues: list[PlanIssue]
    fixed_segments: list[int]
    usage_text: str


# --------------------------------------------------------------------------
# 本地步骤：两种模式共用
# --------------------------------------------------------------------------


def pipeline_prepare(
    project: ProjectPaths,
    cfg: Config,
    force: bool = False,
    on_progress: ProgressFn | None = None,
) -> tuple[IngestManifest, list[ShotTask]]:
    """跑完 ingest 和本地分析，产出任务文件。

    参数：
        project:     项目路径
        cfg:         全部配置
        force:       忽略已有代理文件全部重做
        on_progress: 进度回调
    返回：(IngestManifest, ShotTask 列表)
    抛出：IngestError、AnalyzeError、FFmpegError
    """
    _say(on_progress, "导入素材并转代理文件")
    manifest = ingest_run(
        project,
        cfg,
        force=force,
        on_progress=lambda i, n, name: _say(on_progress, f"[{i}/{n}] 转码 {name}"),
    )

    _say(on_progress, "切镜头、抽帧、算质量分")
    tasks = analyze_prepare(
        project,
        manifest,
        cfg,
        on_progress=lambda i, n, name: _say(on_progress, f"[{i}/{n}] 分析 {name}"),
    )
    return manifest, tasks


def pipeline_review(
    project: ProjectPaths,
    cfg: Config,
    with_preview: bool = True,
    fixed_segments: list[int] | None = None,
    on_progress: ProgressFn | None = None,
) -> list[PlanIssue]:
    """生成审稿文件和低清预览。

    参数：
        project:        项目路径
        cfg:            全部配置
        with_preview:   是否渲染预览
        fixed_segments: 被自动修正过的段号
        on_progress:    进度回调
    返回：仍未解决的校验问题
    抛出：RenderError、FFmpegError
    """
    from .render import render_load_inputs

    analysis, script, edl = render_load_inputs(project)
    return review_build(
        project=project,
        script=script,
        analysis=analysis,
        edl=edl,
        cfg=cfg,
        fixed_segments=fixed_segments,
        with_preview=with_preview,
        on_progress=lambda msg: _say(on_progress, msg),
    )


# --------------------------------------------------------------------------
# AI 步骤：仅 API 模式
# --------------------------------------------------------------------------


def _provider_for(stage: str, cfg: Config) -> LlmProvider:
    """按步骤取 provider。"""
    return llm_get_provider(cfg.llm.provider_for(stage), cfg)


def _record_usage(
    project: ProjectPaths,
    provider: LlmProvider,
    stage: str,
    sink: list[Usage] | None = None,
) -> None:
    """把 provider 本次累计的用量写进日志，并可选地收集到 sink 里。

    参数：
        project:  项目路径（日志写在它的 logs/ 下）
        provider: 刚用过的 provider
        stage:    analyze | script | plan
        sink:     给了就把记录追加进去，供 run 结束时汇总本次花费
    返回：无
    """
    for usage in provider.usage_records():
        usage_append(project.usage_log, provider.name, stage, usage)
        if sink is not None:
            sink.append(usage)


def pipeline_analyze_api(
    project: ProjectPaths,
    cfg: Config,
    force: bool = False,
    on_progress: ProgressFn | None = None,
    usage_sink: list[Usage] | None = None,
) -> Analysis:
    """API 模式：让模型看图，产出 analysis.json。

    每个片段的分析结果按「文件内容 hash + prompt 版本 + 模型名」缓存，
    重跑时只分析新增或改过的片段。

    参数：
        project:     项目路径
        cfg:         全部配置
        force:       忽略缓存全部重看
        on_progress: 进度回调
        usage_sink:  收集本步用量，供 run 汇总
    返回：Analysis，同时写入 work/analysis.json
    抛出：PipelineError、LlmError
    """
    manifest = ingest_load(project)
    tasks = analyze_load_tasks(project)

    provider = _provider_for("analyze", cfg)
    prompt = prompts_read("analyze_shot")
    version = prompts_version("analyze_shot")

    semantics: dict[str, dict] = {}
    total = len(tasks)
    for i, task in enumerate(tasks, start=1):
        media = manifest.clip_by_id(task.clip_id)
        if media is None:
            raise PipelineError(f"任务文件里的片段 «{task.clip_id}» 在 ingest.json 里找不到")

        key = cache_key(media.source_hash, version, f"{provider.name}:{provider.model}")
        cached = None if force else cache_read(project.analysis_cache_dir, key)
        if cached is not None:
            _say(on_progress, f"[{i}/{total}] {task.file} 命中缓存")
            semantics.update(cached)
            continue

        _say(on_progress, f"[{i}/{total}] {task.file} 看图分析")
        images = [
            ImagePart.from_path(project.abs(frame.path), label=f"{ts.shot_id} @{frame.time:.1f}s")
            for ts in task.shots
            for frame in ts.frames
        ]
        got = provider.describe_shots(task.model_dump(mode="json"), prompt, images)
        cache_write(project.analysis_cache_dir, key, got)
        semantics.update(got)

    _record_usage(project, provider, "analyze", usage_sink)

    analysis = analyze_merge_ai(manifest, tasks, semantics)
    models_dump_json(analysis, project.analysis_json)
    return analysis


def pipeline_script_api(
    project: ProjectPaths,
    cfg: Config,
    on_progress: ProgressFn | None = None,
    usage_sink: list[Usage] | None = None,
) -> Script:
    """API 模式：让模型写口播稿，产出 script.json。

    参数：
        project:     项目路径
        cfg:         全部配置
        on_progress: 进度回调
        usage_sink:  收集本步用量
    返回：Script，同时写入 work/script.json
    抛出：PipelineError、LlmError
    """
    if not project.analysis_json.is_file():
        raise PipelineError(
            f"缺少 {project.analysis_json.name}，请先运行：autocut analyze {project.root.name}"
        )
    analysis = models_load_json(Analysis, project.analysis_json)

    provider = _provider_for("script", cfg)
    _say(on_progress, f"用 {provider.name} 写口播稿（风格：{cfg.script.style}）")

    context = script_context(project, analysis, cfg)
    script = provider.write_script(
        context,
        prompts_read("write_script"),
        prompts_style(cfg.script.style),
    )
    _record_usage(project, provider, "script", usage_sink)

    # AI 给的估时不一定准，统一用本地算法重算，后面的时长校验才有意义
    script = script_normalize(script, cfg.script)
    script_save(script, project.script_json)
    return script


def pipeline_plan_api(
    project: ProjectPaths,
    cfg: Config,
    only_segment: int | None = None,
    on_progress: ProgressFn | None = None,
    usage_sink: list[Usage] | None = None,
) -> tuple[Edl, list[PlanIssue], list[int]]:
    """API 模式：让模型排画面，产出 edl.json。

    校验不通过就把具体错误回传给模型重试，最多 cfg.plan.max_retries 次；
    仍然不通过就按比例自动修正，并把被改过的段号返回，由 review 标出来。

    参数：
        project:      项目路径
        cfg:          全部配置
        only_segment: 只重排某一段；None 表示全部
        on_progress:  进度回调
        usage_sink:   收集本步用量
    返回：(Edl, 仍未解决的问题, 被自动修正的段号)
    抛出：PipelineError、LlmError
    """
    if not project.analysis_json.is_file():
        raise PipelineError(f"缺少 {project.analysis_json.name}，请先跑 analyze")
    analysis = models_load_json(Analysis, project.analysis_json)
    script = script_load(project)

    provider = _provider_for("plan", cfg)
    prompt = prompts_read("plan_edl")
    context = plan_context(script, analysis, cfg)

    if only_segment is not None:
        if script.segment_by_id(only_segment) is None:
            raise PipelineError(f"口播稿里没有第 {only_segment} 段")
        # 只把这一段交给模型，其余段落保持原样
        context["segments"] = [
            s for s in context["segments"] if s["seg_id"] == only_segment
        ]

    feedback: str | None = None
    edl: Edl | None = None
    issues: list[PlanIssue] = []

    for attempt in range(cfg.plan.max_retries + 1):
        label = "排画面" if attempt == 0 else f"按校验错误重排（第 {attempt} 次）"
        _say(on_progress, f"用 {provider.name} {label}")
        candidate = provider.plan_edl(context, prompt, feedback)

        if only_segment is not None:
            candidate = _splice_segment(plan_load(project), candidate, only_segment)

        issues = plan_validate(candidate, script, analysis, cfg.plan)
        edl = candidate
        if not issues:
            break
        feedback = plan_issues_text(issues)

    _record_usage(project, provider, "plan", usage_sink)

    if edl is None:  # 理论上不会发生，循环至少跑一轮
        raise PipelineError("排片没有产出任何结果")

    fixed: list[int] = []
    if issues:
        _say(on_progress, f"仍有 {len(issues)} 个问题，按比例自动修正时长")
        edl, fixed = plan_autofix(edl, script, analysis, cfg.plan)
        issues = plan_validate(edl, script, analysis, cfg.plan)

    plan_save(edl, project.edl_json)
    return edl, issues, fixed


def _splice_segment(base: Edl, patch: Edl, seg_id: int) -> Edl:
    """把 patch 里的某一段替换进 base，其余段落保持不动。

    参数：
        base:   原有 EDL
        patch:  只包含目标段的新 EDL
        seg_id: 要替换的段号
    返回：合并后的 Edl
    抛出：PipelineError（patch 里没有这一段）
    """
    new_seg = patch.segment_by_id(seg_id)
    if new_seg is None:
        raise PipelineError(f"模型没有返回第 {seg_id} 段的排片结果")
    segments = [new_seg if s.seg_id == seg_id else s for s in base.segments]
    return Edl(version=base.version, target_duration=base.target_duration, segments=segments)


# --------------------------------------------------------------------------
# 本地降级：不调 AI 也能端到端跑通
# --------------------------------------------------------------------------


def pipeline_draft_local(
    project: ProjectPaths,
    cfg: Config,
    on_progress: ProgressFn | None = None,
) -> tuple[Analysis, Script, Edl]:
    """不调用任何 AI，用本地规则生成三个中间文件。

    语义全部来自文件名描述，口播稿就是描述本身。它的用处是在没有 key、
    没有订阅额度、或要验证流水线本身时把六步跑通，不是正式出片路径。

    参数：
        project:     项目路径
        cfg:         全部配置
        on_progress: 进度回调
    返回：(Analysis, Script, Edl)
    抛出：PipelineError
    """
    from .analyze import analyze_draft_analysis

    manifest = ingest_load(project)
    tasks = analyze_load_tasks(project)

    _say(on_progress, "用文件名描述拼 analysis.json（草稿）")
    analysis = analyze_draft_analysis(manifest, tasks)
    models_dump_json(analysis, project.analysis_json)

    _say(on_progress, "拼 script.json（草稿）")
    script = script_draft(project, analysis, cfg)
    script_save(script, project.script_json)

    _say(on_progress, "本地贪心排片")
    edl = plan_draft(script, analysis, cfg)
    plan_save(edl, project.edl_json)

    return analysis, script, edl


# --------------------------------------------------------------------------
# 完整流程
# --------------------------------------------------------------------------


@dataclass
class ScriptPhaseResult:
    """第一步（出脚本）的结果。"""

    script: Script
    script_md: str
    budget: dict
    warnings: list[str]
    usage_text: str


@dataclass
class VideoPhaseResult:
    """第二步（出片）的结果。"""

    script: Script
    edl: Edl
    changed_segments: list[int]
    issues: list[PlanIssue]
    fixed_segments: list[int]
    video: str
    duration: float
    warnings: list[str]
    usage_text: str


def pipeline_write_script(
    project: ProjectPaths,
    cfg: Config,
    force: bool = False,
    draft: bool = False,
    on_progress: ProgressFn | None = None,
) -> ScriptPhaseResult:
    """第一步：出脚本，停下来等人改。

    API 模式会跑完 prepare → analyze → script；Agent 模式只认已有的
    work/script.json（那是 Claude Code 自己写的），只负责把它渲染成
    review/script.md 供人阅读和编辑。

    两种模式最后都落到同一个产物：review/script.md。改它，再跑第二步。

    参数：
        project:     项目路径
        cfg:         全部配置
        force:       忽略缓存重做
        draft:       不调 AI，用本地规则拼草稿
        on_progress: 进度回调
    返回：ScriptPhaseResult
    抛出：PipelineError、LlmError、FFmpegError
    """
    from .models import Analysis, models_load_json

    warnings: list[str] = []
    spent: list[Usage] = []

    if cfg.run.mode == "api" or draft:
        pipeline_prepare(project, cfg, force=force, on_progress=on_progress)
        if draft:
            analysis, script, _ = pipeline_draft_local(project, cfg, on_progress=on_progress)
        else:
            analysis = pipeline_analyze_api(
                project, cfg, force=force, on_progress=on_progress, usage_sink=spent
            )
            script = pipeline_script_api(
                project, cfg, on_progress=on_progress, usage_sink=spent
            )
    else:
        # Agent 模式：analysis.json 和 script.json 由 Claude Code 写
        if not project.analysis_json.is_file():
            raise PipelineError(
                f"缺少 {project.analysis_json.name}。Agent 模式请先运行 "
                f"autocut prepare {project.root.name}，看帧图写 analysis.json。"
            )
        analysis = models_load_json(Analysis, project.analysis_json)
        script = script_load(project)

    budget = script_footage_budget(analysis, cfg)
    over = script.total_duration() - budget["max_script_seconds"]
    if over > 0.5:
        warnings.append(
            f"稿子 {script.total_duration():.1f}s 超过素材能撑的 "
            f"{budget['max_script_seconds']:.1f}s（超 {over:.1f}s），"
            f"排片会放不下；删几句，或者开 reuse_shots 允许重复用镜头"
        )
    if len(script.segments) > budget["max_segments"]:
        warnings.append(
            f"稿子 {len(script.segments)} 段，超过素材能配的 {budget['max_segments']} 段"
        )
    warnings += script_check_duration(script, cfg.script)

    _say(on_progress, "写 review/script.md")
    project.review.mkdir(parents=True, exist_ok=True)
    markdown = script_to_markdown(script, analysis, None)
    project.review_script_md.write_text(markdown, encoding="utf-8")

    return ScriptPhaseResult(
        script=script,
        script_md=str(project.review_script_md),
        budget=budget,
        warnings=warnings,
        usage_text=usage_summary(spent),
    )


def pipeline_sync_script(
    project: ProjectPaths,
    cfg: Config,
    on_progress: ProgressFn | None = None,
) -> tuple[Script, list[int]]:
    """把 review/script.md 上的人工改动回填进 work/script.json。

    第二步开始前必须先做这件事，否则排片排的还是改之前的稿子。

    参数：
        project:     项目路径
        cfg:         全部配置
        on_progress: 进度回调
    返回：(回填并重算估时后的 Script, 文字有改动的段号)
    抛出：ScriptError
    """
    from .render import render_sync_script_md

    _say(on_progress, "回填 review/script.md 的改动")
    script = script_load(project)
    return render_sync_script_md(project, script, cfg)


def pipeline_make_video(
    project: ProjectPaths,
    cfg: Config,
    draft: bool = False,
    on_progress: ProgressFn | None = None,
) -> VideoPhaseResult:
    """第二步：按（可能被改过的）脚本排片并出片。

    先回填 review/script.md，再排画面，最后出成片。
    Agent 模式下 edl.json 由 Claude Code 写，本函数只认已有的那份。

    参数：
        project:     项目路径
        cfg:         全部配置
        draft:       不调 AI，用本地贪心排片
        on_progress: 进度回调
    返回：VideoPhaseResult
    抛出：PipelineError、LlmError、FFmpegError、RenderError
    """
    from .models import Analysis, models_load_json
    from .plan import plan_load
    from .render import render_run

    script, changed = pipeline_sync_script(project, cfg, on_progress=on_progress)

    if not project.analysis_json.is_file():
        raise PipelineError(f"缺少 {project.analysis_json.name}，请先跑第一步")
    analysis = models_load_json(Analysis, project.analysis_json)

    spent: list[Usage] = []
    fixed: list[int] = []
    if draft:
        _say(on_progress, "本地贪心排片")
        edl = plan_draft(script, analysis, cfg)
        plan_save(edl, project.edl_json)
        issues = plan_validate(edl, script, analysis, cfg.plan)
    elif cfg.run.mode == "api":
        edl, issues, fixed = pipeline_plan_api(
            project, cfg, on_progress=on_progress, usage_sink=spent
        )
    else:
        # Agent 模式：edl.json 由 Claude Code 写
        edl = plan_load(project)
        issues = plan_validate(edl, script, analysis, cfg.plan)

    _say(on_progress, "出片")
    # 上面 pipeline_sync_script 已经回填过了，不要再做一次
    rendered = render_run(project, cfg, on_progress=on_progress, sync_script=False)

    return VideoPhaseResult(
        script=script,
        edl=edl,
        changed_segments=changed,
        issues=issues,
        fixed_segments=fixed,
        video=rendered.video,
        duration=rendered.duration,
        warnings=rendered.warnings,
        usage_text=usage_summary(spent),
    )


def _voice_base_edl(
    project: ProjectPaths,
    script: Script,
    analysis: Analysis,
    cfg: Config,
    on_progress: ProgressFn | None = None,
) -> Edl:
    """拿到一版可供配音重排的 EDL。

    已经排过片就用现成的（保住用户审过的画面选择）；没排过就现排一版——
    而且是拿**真实配音时长**当目标排，不是先按估算排完再拉伸。

    参数：
        project:     项目路径
        script:      口播稿
        analysis:    镜头清单
        cfg:         全部配置
        on_progress: 进度回调
    返回：Edl
    抛出：VoiceError、PipelineError、LlmError
    """
    from .plan import plan_load
    from .voice import voice_apply_durations, voice_scan

    if project.edl_json.is_file():
        return plan_load(project)

    _say(on_progress, "还没排过片，直接按配音时长排一版")
    clips = voice_scan(project, cfg)
    with_real_durations, _ = voice_apply_durations(script, clips)
    # 先把真实时长落盘，排片才会照着它排
    script_save(with_real_durations, project.script_json)

    if cfg.run.mode == "api":
        edl, _, _ = pipeline_plan_api(project, cfg, on_progress=on_progress)
        return edl

    # Agent 模式下 edl.json 本该由 Claude Code 写；这里给个本地贪心的底，
    # 保证「定稿 → 出音频 → 出片」这条路不用先跑一遍出片也能走通
    _say(on_progress, "本地贪心排片")
    edl = plan_draft(with_real_durations, analysis, cfg)
    plan_save(edl, project.edl_json)
    return edl


def pipeline_voice_reflow(
    project: ProjectPaths,
    cfg: Config,
    render: bool = True,
    track: Path | None = None,
    on_progress: ProgressFn | None = None,
) -> "VoiceReflowResult":
    """按 voice/ 下的真实配音排画面，并可选地直接出片。

    这是「画面迁就声音」那条路：录好的音或 TTS 生成的音有多长，
    对应那段画面就剪多长，所以声画严丝合缝。

    **还没排过片也能直接跑**：这时会拿真实配音时长当目标现排一版，
    而不是先按估算排一版再拉伸。定了稿就去出音频的话，走这条更省事也更准
    —— 中间那版按估算排的画面反正要被重排，排了是白排。

    参数：
        project:     项目路径
        cfg:         全部配置
        render:      True 时排完直接出片
        track:       整条配音轨；给了就先按停顿切成一段一段写进 voice/
        on_progress: 进度回调
    返回：VoiceReflowResult
    抛出：VoiceError、PipelineError、FFmpegError
    """
    from .models import Analysis, models_load_json
    from .render import render_run
    from .voice import voice_reflow, voice_save, voice_scan, voice_track_paths

    if not project.analysis_json.is_file():
        raise PipelineError(f"缺少 {project.analysis_json.name}，请先跑第一步")
    analysis = models_load_json(Analysis, project.analysis_json)
    script = script_load(project)

    if track is not None:
        from .voice import voice_split_track

        _say(on_progress, f"按停顿把 {track.name} 切成 {len(script.segments)} 段")
        clips = voice_split_track(project, track, script, cfg)
        for clip in clips:
            _say(on_progress, f"  第 {clip.seg_id} 段 {clip.duration:.2f}s")

    edl = _voice_base_edl(project, script, analysis, cfg, on_progress=on_progress)

    _say(on_progress, "读配音时长并重排画面")
    result = voice_reflow(project, script, edl, analysis, cfg)
    voice_save(project, result)

    if render:
        paths = voice_track_paths(result, result.script)
        if paths is None:
            _say(on_progress, "有段落缺配音，这次不混配音轨")
        _say(on_progress, "出片")
        render_run(
            project, cfg, on_progress=on_progress, sync_script=False, voice_paths=paths
        )

    return result


def pipeline_run(
    project: ProjectPaths,
    cfg: Config,
    force: bool = False,
    draft: bool = False,
    with_preview: bool = True,
    on_progress: ProgressFn | None = None,
) -> RunResult:
    """一次跑完 ingest → analyze → script → plan → review。

    参数：
        project:      项目路径
        cfg:          全部配置
        force:        忽略缓存重做
        draft:        True 时用本地规则代替 AI（自测用）
        with_preview: 是否渲染低清预览
        on_progress:  进度回调
    返回：RunResult
    抛出：PipelineError、LlmError、FFmpegError
    """
    manifest, tasks = pipeline_prepare(project, cfg, force=force, on_progress=on_progress)

    if draft:
        analysis, script, edl = pipeline_draft_local(project, cfg, on_progress=on_progress)
        fixed: list[int] = []
        usage_text = usage_summary([])
    else:
        spent: list[Usage] = []
        analysis = pipeline_analyze_api(
            project, cfg, force=force, on_progress=on_progress, usage_sink=spent
        )
        script = pipeline_script_api(project, cfg, on_progress=on_progress, usage_sink=spent)
        edl, issues, fixed = pipeline_plan_api(
            project, cfg, on_progress=on_progress, usage_sink=spent
        )
        usage_text = usage_summary(spent)

    _say(on_progress, "生成审稿文件和预览")
    issues = review_build(
        project=project,
        script=script,
        analysis=analysis,
        edl=edl,
        cfg=cfg,
        fixed_segments=fixed,
        with_preview=with_preview,
        on_progress=lambda msg: _say(on_progress, msg),
    )

    return RunResult(
        manifest=manifest,
        analysis=analysis,
        script=script,
        edl=edl,
        issues=issues,
        fixed_segments=fixed,
        usage_text=usage_text,
    )


__all__ = [
    "PipelineError",
    "ScriptPhaseResult",
    "VideoPhaseResult",
    "pipeline_make_video",
    "pipeline_sync_script",
    "pipeline_voice_reflow",
    "pipeline_write_script",
    "RunResult",
    "pipeline_analyze_api",
    "pipeline_draft_local",
    "pipeline_plan_api",
    "pipeline_prepare",
    "pipeline_review",
    "pipeline_run",
    "pipeline_script_api",
]
