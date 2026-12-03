"""review：人工确认，流程在这里暂停。

产出三样东西：
    review/script.md   — 带时间码的口播稿，用户可以直接改文字
    review/plan.md     — 每段用了哪些镜头、几秒到几秒，被自动修正过的段会标出来
    review/preview.mp4 — 540p 低清预览，方便手机上快速看

依赖：config、paths、models、script、plan、ingest（定位代理文件）、ffmpeg。
"""

from __future__ import annotations

from collections.abc import Callable

from .config import Config
from .ffmpeg import ffmpeg_has_filter, ffmpeg_render_edl
from .ingest import ingest_proxy_map
from .models import Analysis, Edl, Script
from .paths import ProjectPaths
from .plan import PlanIssue, plan_validate
from .render import render_write_burn_subtitles
from .script import script_format_timecode, script_timeline, script_to_markdown

ProgressFn = Callable[[str], None]


def review_plan_markdown(
    script: Script,
    analysis: Analysis,
    edl: Edl,
    issues: list[PlanIssue],
    fixed_segments: list[int] | None = None,
) -> str:
    """生成 review/plan.md：用人能看懂的表格列出排片结果。

    参数：
        script:         口播稿
        analysis:       镜头清单
        edl:            剪辑决策表
        issues:         校验遗留问题，会在表格下面逐条列出
        fixed_segments: 被自动修正过的段号，在表格里标出来
    返回：Markdown 文本
    """
    fixed = set(fixed_segments or [])
    spans = script_timeline(script, edl)

    def cell(text: str) -> str:
        """转义表格单元格里的竖线，否则一条竖线就把整行撑坏。"""
        return text.replace("|", "\\|")

    lines = [
        f"# 排片结果：{script.title}",
        "",
        f"共 {len(edl.segments)} 段，画面总长 {edl.duration():.1f}s，"
        f"目标 {edl.target_duration:.0f}s。",
        "",
        "| 段 | 时间码 | 文字 | 画面 | 画面/朗读 | 备注 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]

    for seg, (start, end) in zip(script.segments, spans, strict=True):
        edl_seg = edl.segment_by_id(seg.seg_id)
        if edl_seg is None:
            lines.append(
                f"| {seg.seg_id} | – | {cell(seg.text)} | **没有排画面** | – | 需要补 |"
            )
            continue

        cut_desc = "<br>".join(
            f"`{cut.shot_id}` {cut.in_:.1f}–{cut.out_:.1f}s"
            f"（{cell(_shot_label(analysis, cut.shot_id))}）"
            for cut in edl_seg.cuts
        )
        drift = edl_seg.duration() - seg.est_duration
        note_parts: list[str] = []
        if seg.seg_id in fixed:
            note_parts.append("⚠️ 时长已自动修正")
        if edl_seg.reason:
            note_parts.append(edl_seg.reason)

        lines.append(
            f"| {seg.seg_id} "
            f"| {script_format_timecode(start)}–{script_format_timecode(end)} "
            f"| {cell(seg.text)} "
            f"| {cut_desc} "
            f"| {edl_seg.duration():.1f}s / {seg.est_duration:.1f}s（{drift:+.1f}s） "
            f"| {cell('；'.join(note_parts)) or '–'} |"
        )

    lines.append("")
    if issues:
        lines += ["## 仍需注意", ""]
        lines += [f"- {issue}" for issue in issues]
        lines.append("")

    lines += [
        "## 怎么改",
        "",
        "- 改文字：直接编辑 `review/script.md`，段号 `[n]` 不要动",
        "- 换镜头或改时间：编辑 `work/edl.json`",
        "- 只重排某一段：`autocut plan <项目> --only <段号>`",
        "- 确认无误后出片：`autocut render <项目>`",
        "",
    ]
    return "\n".join(lines)


def _shot_label(analysis: Analysis, shot_id: str) -> str:
    """取镜头的可读说明：优先 AI 写的 summary，退回片段描述。"""
    shot = analysis.shot_by_id(shot_id)
    if shot is not None and shot.summary:
        return shot.summary
    clip = analysis.clip_of_shot(shot_id)
    return clip.description if clip is not None else "?"


def review_build(
    project: ProjectPaths,
    script: Script,
    analysis: Analysis,
    edl: Edl,
    cfg: Config,
    fixed_segments: list[int] | None = None,
    with_preview: bool = True,
    on_progress: ProgressFn | None = None,
) -> list[PlanIssue]:
    """生成审稿文件和低清预览。

    参数：
        project:        项目路径
        script:         口播稿
        analysis:       镜头清单
        edl:            剪辑决策表
        cfg:            全部配置
        fixed_segments: 被自动修正过的段号
        with_preview:   是否渲染低清预览（关掉可以省时间）
        on_progress:    进度回调，参数是当前在做什么
    返回：仍未解决的校验问题列表
    抛出：FFmpegError（预览渲染失败）
    """
    project.make_dirs()
    issues = plan_validate(edl, script, analysis, cfg.plan)

    if on_progress is not None:
        on_progress("写 review/script.md")
    project.review_script_md.write_text(
        script_to_markdown(script, analysis, edl), encoding="utf-8"
    )

    if on_progress is not None:
        on_progress("写 review/plan.md")
    project.review_plan_md.write_text(
        review_plan_markdown(script, analysis, edl, issues, fixed_segments),
        encoding="utf-8",
    )

    if with_preview:
        if on_progress is not None:
            on_progress("渲染 540p 预览")
        # 预览默认烧字幕，方便肉眼检查文字和画面有没有对齐；
        # 这份 ffmpeg 没编 ass 滤镜时就不烧，预览本身比字幕重要。
        ass_path = None
        if ffmpeg_has_filter("ass"):
            from dataclasses import replace

            burn_cfg = replace(cfg, render=replace(cfg.render, subtitles="burn"))
            ass_path = render_write_burn_subtitles(project, script, edl, burn_cfg)
            if ass_path is not None:
                preview_ass = project.review / "preview.ass"
                preview_ass.write_text(ass_path.read_text(encoding="utf-8"), encoding="utf-8")
                ass_path = preview_ass

        ffmpeg_render_edl(
            edl=edl,
            proxy_of_shot=ingest_proxy_map(project, analysis),
            dst=project.review_preview,
            cfg=cfg.render,
            ass_path=ass_path,
            height=cfg.review.preview_height,
        )

    return issues
