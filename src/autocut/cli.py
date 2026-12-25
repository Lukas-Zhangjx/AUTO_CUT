"""cli：命令行入口，只做组装。

解析参数 → 调对应模块的公开函数 → 打印结果。这里不实现任何业务逻辑，
所有编排在 pipeline，所有规则在各自的模块里。

依赖：全部模块。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import __version__
from .config import Config, ConfigError, config_load, config_override
from .ffmpeg import FFmpegError, ffmpeg_require_binaries
from .models import models_schema
from .paths import (
    ProjectNotFoundError,
    ProjectPaths,
    paths_create_project,
    paths_list_projects,
    paths_resolve_project,
)
from .prompts import prompts_list_styles

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="AutoCut：把一个文件夹里的多个空镜片段自动粗剪成 9:16 竖屏视频，并生成对齐的中文口播稿。",
)
console = Console()
err_console = Console(stderr=True)

# 所有命令共用的项目参数
_PROJECT_ARG = typer.Argument(..., help="项目文件夹名，或一个完整路径")


def _fail(message: str) -> None:
    """打印错误并以 1 退出。"""
    # 错误消息里常出现 [ingest]、[llm.gemini] 这类配置节名，
    # 不转义的话会被 Rich 当成标记吃掉，用户就看不到该改哪一节了
    err_console.print(f"[bold red]出错了[/bold red] {escape(message)}")
    raise typer.Exit(code=1)


def _load(name: str, **overrides: object) -> tuple[ProjectPaths, Config]:
    """解析项目并加载配置（含命令行覆盖）。

    优先级从低到高：仓库 config.toml → 项目 config.toml → brief.txt → 命令行。
    brief 排在命令行之前，所以 `--style` 永远盖得过 brief 里写的风格。

    参数：
        name:      项目名或路径
        overrides: provider / style / subtitles / target_duration / mode
    返回：(ProjectPaths, Config)
    """
    from .brief import brief_apply, brief_read

    try:
        bootstrap = config_load()
        project = paths_resolve_project(name, bootstrap.run.projects_dir)
        cfg = config_load(project.root)

        brief = brief_read(project.brief)
        cfg, notes = brief_apply(cfg, brief, prompts_list_styles())
        for note in notes:
            console.print(f"  [dim]·[/dim] {escape(note)}")

        return project, config_override(cfg, **overrides)
    except (ProjectNotFoundError, ConfigError) as exc:
        _fail(str(exc))
        raise  # 只为类型检查，_fail 已经退出


def _progress(message: str) -> None:
    """统一的进度打印。"""
    console.print(f"  [dim]·[/dim] {message}")


def _print_warnings(warnings: list[str]) -> None:
    """打印提醒列表。"""
    for text in warnings:
        console.print(f"  [yellow]提醒[/yellow] {escape(text)}")


# --------------------------------------------------------------------------
# 项目管理
# --------------------------------------------------------------------------


@app.command("new")
def cmd_new(name: str = typer.Argument(..., help="新项目名称")) -> None:
    """建项目文件夹和空的 brief.txt。"""
    cfg = config_load()
    try:
        project = paths_create_project(name, cfg.run.projects_dir)
    except FileExistsError as exc:
        _fail(str(exc))
        return

    console.print(f"[green]建好了[/green] {project.root}")
    console.print(f"  把素材放进 [bold]{project.clips}[/bold]，文件名就是片段描述")
    console.print(f"  例如：01_Lidl门口_推车进门.mp4")
    console.print(f"  主题可以写在 {project.brief.name} 里（可选）")
    console.print(f"\n然后在仓库里对 Claude Code 说「剪 {name}」，或运行：autocut run {name}")


@app.command("demo")
def cmd_demo(
    name: str = typer.Argument("demo", help="示例项目名"),
) -> None:
    """生成一个带合成素材的示例项目，用来试跑流水线（需要 FFmpeg）。"""
    from .demo import demo_clip_count, demo_create_project

    cfg = config_load()
    try:
        project = demo_create_project(
            name,
            cfg,
            on_progress=lambda i, n, f: _progress(f"[{i}/{n}] 生成 {f}"),
        )
    except (FileExistsError, FFmpegError) as exc:
        _fail(str(exc))
        return

    console.print(f"[green]示例项目好了[/green] {project.root}（{demo_clip_count()} 段合成素材）")
    console.print(
        f"  不调 AI 跑通全流程：[bold]autocut run {name} --draft[/bold]，"
        f"然后 [bold]autocut render {name}[/bold]"
    )


@app.command("projects")
def cmd_projects() -> None:
    """列出所有已有项目。"""
    cfg = config_load()
    names = paths_list_projects(cfg.run.projects_dir)
    if not names:
        console.print(f"[yellow]{cfg.run.projects_dir} 下还没有项目[/yellow]")
        console.print("用 autocut new <名称> 新建一个")
        return

    table = Table("项目", "素材数", "状态")
    for name in names:
        project = paths_resolve_project(name, cfg.run.projects_dir)
        clips = len(list(project.clips.glob("*"))) if project.clips.is_dir() else 0
        table.add_row(name, str(clips), _project_state(project))
    console.print(table)


def _project_state(project: ProjectPaths) -> str:
    """用产物文件推断项目进行到哪一步了。"""
    if project.out_video.is_file():
        return "已出片"
    if project.review_preview.is_file():
        return "待确认"
    if project.edl_json.is_file():
        return "已排片"
    if project.script_json.is_file():
        return "已写稿"
    if project.analysis_json.is_file():
        return "已分析"
    if project.ingest_json.is_file():
        return "已导入"
    return "未开始"


# --------------------------------------------------------------------------
# 流水线
# --------------------------------------------------------------------------


@app.command("prepare")
def cmd_prepare(
    project_name: str = _PROJECT_ARG,
    force: bool = typer.Option(False, "--force", help="忽略已有代理文件，全部重做"),
) -> None:
    """本地处理素材并生成 work/tasks/ 任务文件（Agent 模式第 1 步）。"""
    from .pipeline import pipeline_prepare

    project, cfg = _load(project_name)
    try:
        manifest, tasks = pipeline_prepare(project, cfg, force=force, on_progress=_progress)
    except (FFmpegError, RuntimeError) as exc:
        _fail(str(exc))
        return

    shots = sum(len(t.shots) for t in tasks)
    console.print(
        f"[green]准备好了[/green] {len(manifest.clips)} 个片段、{shots} 个镜头"
    )
    console.print(f"  任务文件：{project.tasks_dir}")
    console.print(f"  帧图：{project.frames_dir}")
    console.print("\n接下来：按 prompts/analyze_shot.md 写 work/analysis.json，"
                  f"然后运行 autocut validate analysis {project_name}")


@app.command("analyze")
def cmd_analyze(
    project_name: str = _PROJECT_ARG,
    force: bool = typer.Option(False, "--force", help="忽略缓存，重新看图"),
    provider: str | None = typer.Option(None, "--provider", help="临时指定 provider"),
    draft: bool = typer.Option(False, "--draft", help="不调 AI，用文件名描述拼草稿"),
) -> None:
    """重新分析素材（API 模式；Agent 模式下由 Claude 直接写 analysis.json）。"""
    from .pipeline import pipeline_analyze_api, pipeline_draft_local

    project, cfg = _load(project_name, provider=provider)

    if not draft and provider is None and cfg.run.mode == "agent":
        _fail(
            "当前是 Agent 模式：analysis.json 应由 Claude Code 看帧图后自己写。\n"
            "要用 API 模式请加 --provider，或改 config.toml 里 mode = \"api\"；"
            "只想要本地草稿请加 --draft。"
        )
        return

    try:
        if draft:
            analysis, _, _ = pipeline_draft_local(project, cfg, on_progress=_progress)
        else:
            analysis = pipeline_analyze_api(project, cfg, force=force, on_progress=_progress)
    except RuntimeError as exc:
        _fail(str(exc))
        return

    console.print(
        f"[green]分析完成[/green] {len(analysis.clips)} 个片段、"
        f"{len(analysis.shots())} 个镜头 → {project.analysis_json}"
    )


@app.command("script")
def cmd_script(
    project_name: str = _PROJECT_ARG,
    style: str | None = typer.Option(None, "--style", help=f"风格：{' / '.join(prompts_list_styles()) or 'default'}"),
    target: int | None = typer.Option(None, "--target", help="目标时长（秒）"),
    provider: str | None = typer.Option(None, "--provider", help="临时指定 provider"),
    draft: bool = typer.Option(False, "--draft", help="不调 AI，用文件名描述拼草稿"),
    force: bool = typer.Option(False, "--force", help="忽略缓存，重新看图"),
) -> None:
    """第一步：出脚本，停下来等你改。

    API 模式会从素材一路跑到脚本；Agent 模式读 Claude Code 写好的 script.json。
    两种模式都产出 review/script.md，改它，然后跑 autocut video。
    """
    from .pipeline import pipeline_write_script

    project, cfg = _load(
        project_name,
        style=style,
        target_duration=target,
        provider=provider,
        mode="api" if provider is not None else None,
    )
    try:
        result = pipeline_write_script(
            project, cfg, force=force, draft=draft, on_progress=_progress
        )
    except (FFmpegError, RuntimeError) as exc:
        _fail(str(exc))
        return

    script = result.script
    budget = result.budget
    console.print(
        f"\n[green]脚本好了[/green] {len(script.segments)} 段，"
        f"预计 {script.total_duration():.1f}s"
        f"（素材能撑 {budget['max_script_seconds']:.1f}s）"
    )
    console.print(f"  风格：{cfg.script.style}　目标时长：{cfg.script.target_duration}s")
    console.print(f"  {result.usage_text}")
    console.print(f"  脚本：{result.script_md}")
    _print_warnings(result.warnings)
    console.print(
        f"\n改完文字后出片：[bold]autocut video {project_name}[/bold]\n"
        f"[dim]段号 {escape('[n]')} 不要动，render 按它回填[/dim]"
    )


@app.command("sync")
def cmd_sync(project_name: str = _PROJECT_ARG) -> None:
    """把 review/script.md 上的改动回填进 work/script.json。"""
    from .pipeline import pipeline_sync_script

    project, cfg = _load(project_name)
    try:
        script, changed = pipeline_sync_script(project, cfg, on_progress=_progress)
    except RuntimeError as exc:
        _fail(str(exc))
        return

    if changed:
        console.print(
            f"[green]回填了[/green] 第 {'、'.join(map(str, changed))} 段，"
            f"全片现在 {script.total_duration():.1f}s"
        )
    else:
        console.print("[dim]文字没有改动[/dim]")


@app.command("video")
def cmd_video(
    project_name: str = _PROJECT_ARG,
    draft: bool = typer.Option(False, "--draft", help="不调 AI，用本地贪心排片"),
    provider: str | None = typer.Option(None, "--provider", help="临时指定 provider"),
    subs: str | None = typer.Option(None, "--subs", help="字幕：burn | none"),
) -> None:
    """第二步：按（改过的）脚本排片并出片。"""
    from .pipeline import pipeline_make_video

    if subs is not None and subs not in ("burn", "none"):
        _fail("--subs 只能是 burn 或 none")
        return

    project, cfg = _load(
        project_name,
        provider=provider,
        subtitles=subs,
        mode="api" if provider is not None else None,
    )
    try:
        result = pipeline_make_video(project, cfg, draft=draft, on_progress=_progress)
    except (FFmpegError, RuntimeError) as exc:
        _fail(str(exc))
        return

    console.print(f"\n[green]出片完成[/green] {result.video}（{result.duration:.1f}s）")
    if result.changed_segments:
        console.print(
            f"  回填了第 {'、'.join(map(str, result.changed_segments))} 段的文字改动"
        )
    if result.fixed_segments:
        console.print(
            f"  [yellow]自动修正了第 {'、'.join(map(str, result.fixed_segments))} 段的时长[/yellow]"
        )
    console.print(f"  {result.usage_text}")
    console.print(f"  文稿：{project.out_script_md}")
    console.print(f"  字幕：{project.out_srt}")
    _print_warnings(result.warnings + [str(i) for i in result.issues])


@app.command("plan")
def cmd_plan(
    project_name: str = _PROJECT_ARG,
    only: int | None = typer.Option(None, "--only", help="只重排某一段"),
    provider: str | None = typer.Option(None, "--provider", help="临时指定 provider"),
) -> None:
    """重排全部或某一段的画面（API 模式）。"""
    from .pipeline import pipeline_plan_api

    project, cfg = _load(project_name, provider=provider)
    if cfg.run.mode == "agent" and provider is None:
        _fail(
            "当前是 Agent 模式：edl.json 应由 Claude Code 按 prompts/plan_edl.md 写。\n"
            "要用 API 模式请加 --provider，或改 config.toml 里 mode = \"api\"。"
        )
        return

    try:
        edl, issues, fixed = pipeline_plan_api(
            project, cfg, only_segment=only, on_progress=_progress
        )
    except RuntimeError as exc:
        _fail(str(exc))
        return

    console.print(
        f"[green]排好了[/green] {len(edl.segments)} 段，画面总长 {edl.duration():.1f}s"
        f" → {project.edl_json}"
    )
    if fixed:
        console.print(f"  [yellow]自动修正了第 {'、'.join(map(str, fixed))} 段的时长[/yellow]")
    _print_warnings([str(i) for i in issues])


@app.command("review")
def cmd_review(
    project_name: str = _PROJECT_ARG,
    no_preview: bool = typer.Option(False, "--no-preview", help="不渲染低清预览，快一些"),
) -> None:
    """生成审稿文件和低清预览（Agent 模式第 5 步，流程在这里暂停）。"""
    from .pipeline import pipeline_review

    project, cfg = _load(project_name)
    try:
        issues = pipeline_review(
            project, cfg, with_preview=not no_preview, on_progress=_progress
        )
    except (FFmpegError, RuntimeError) as exc:
        _fail(str(exc))
        return

    console.print("[green]审稿文件好了[/green]")
    console.print(f"  文稿：{project.review_script_md}")
    console.print(f"  排片：{project.review_plan_md}")
    if not no_preview:
        console.print(f"  预览：{project.review_preview}")
    _print_warnings([str(i) for i in issues])
    console.print(
        f"\n确认无误后出片：[bold]autocut render {project_name}[/bold]\n"
        f"改文字直接编辑 review/script.md；换镜头编辑 work/edl.json"
    )


@app.command("render")
def cmd_render(
    project_name: str = _PROJECT_ARG,
    subs: str | None = typer.Option(None, "--subs", help="字幕：burn | none"),
) -> None:
    """读取修改后的文稿和 EDL，出成片。"""
    from .render import render_run

    if subs is not None and subs not in ("burn", "none"):
        _fail('--subs 只能是 burn 或 none')
        return

    project, cfg = _load(project_name, subtitles=subs)
    try:
        result = render_run(project, cfg, on_progress=_progress)
    except (FFmpegError, RuntimeError) as exc:
        _fail(str(exc))
        return

    console.print(f"[green]出片完成[/green] {result.video}（{result.duration:.1f}s）")
    console.print(f"  文稿：{project.out_script_md}")
    console.print(f"  字幕：{project.out_srt}")
    console.print(f"  决策表：{project.out_edl}")
    if result.changed_segments:
        console.print(
            f"  回填了第 {'、'.join(map(str, result.changed_segments))} 段的文字改动"
        )
    _print_warnings(result.warnings)


@app.command("run")
def cmd_run(
    project_name: str = _PROJECT_ARG,
    auto: bool = typer.Option(False, "--auto", help="跳过人工确认，直接出片"),
    force: bool = typer.Option(False, "--force", help="忽略缓存，全部重做"),
    draft: bool = typer.Option(False, "--draft", help="不调 AI，用本地规则跑通全流程"),
    provider: str | None = typer.Option(None, "--provider", help="临时指定 provider"),
    style: str | None = typer.Option(None, "--style", help="口播稿风格"),
    target: int | None = typer.Option(None, "--target", help="目标时长（秒）"),
    subs: str | None = typer.Option(None, "--subs", help="字幕：burn | none"),
) -> None:
    """一次跑完 ingest → analyze → script → plan → review，然后停下等确认。"""
    from .pipeline import pipeline_run
    from .render import render_run

    project, cfg = _load(
        project_name,
        provider=provider,
        style=style,
        target_duration=target,
        subtitles=subs,
        mode="api" if provider is not None else None,
    )
    if cfg.run.mode == "agent" and not draft and provider is None:
        _fail(
            "当前是 Agent 模式，不该用 autocut run：\n"
            "在仓库里对 Claude Code 说「剪 " + project_name + "」，它会按 CLAUDE.md 一步步来。\n"
            "想让程序自己调云端模型请加 --provider gemini，"
            "想不调 AI 验证流水线请加 --draft。"
        )
        return

    try:
        result = pipeline_run(
            project, cfg, force=force, draft=draft, with_preview=True, on_progress=_progress
        )
    except (FFmpegError, RuntimeError) as exc:
        _fail(str(exc))
        return

    console.print(
        f"\n[green]跑完了[/green] {len(result.script.segments)} 段，"
        f"画面总长 {result.edl.duration():.1f}s"
    )
    console.print(f"  {result.usage_text}")
    console.print(f"  文稿：{project.review_script_md}")
    console.print(f"  排片：{project.review_plan_md}")
    console.print(f"  预览：{project.review_preview}")
    if result.fixed_segments:
        console.print(
            f"  [yellow]自动修正了第 {'、'.join(map(str, result.fixed_segments))} 段的时长[/yellow]"
        )
    _print_warnings([str(i) for i in result.issues])

    if not auto:
        console.print(
            f"\n看完预览后出片：[bold]autocut render {project_name}[/bold]"
        )
        return

    console.print("\n[dim]--auto：跳过人工确认，直接出片[/dim]")
    try:
        rendered = render_run(project, cfg, on_progress=_progress)
    except (FFmpegError, RuntimeError) as exc:
        _fail(str(exc))
        return
    console.print(f"[green]出片完成[/green] {rendered.video}（{rendered.duration:.1f}s）")
    _print_warnings(rendered.warnings)


# --------------------------------------------------------------------------
# Agent 模式辅助命令
# --------------------------------------------------------------------------


@app.command("voice")
def cmd_voice(
    project_name: str = _PROJECT_ARG,
    track: str | None = typer.Option(
        None, "--track", help="整条配音轨；剪映只能整条导出时用它，会按停顿自动切开"
    ),
    no_render: bool = typer.Option(False, "--no-render", help="只重排，不出片"),
    subs: str | None = typer.Option(None, "--subs", help="字幕：burn | none"),
) -> None:
    """按真实配音重排画面并出片。

    把配音按段号放进项目的 voice/ 目录（01.m4a、02.m4a……），
    段号对应 review/script.md 里的段号。画面会按每段配音的真实长度重剪。

    只有整条音轨的话用 --track 指过去，会按停顿自动切成一段一段。
    """
    from pathlib import Path as _Path
    from .pipeline import pipeline_voice_reflow

    if subs is not None and subs not in ("burn", "none"):
        _fail("--subs 只能是 burn 或 none")
        return

    project, cfg = _load(project_name, subtitles=subs)
    try:
        result = pipeline_voice_reflow(
            project,
            cfg,
            render=not no_render,
            track=_Path(track).expanduser() if track else None,
            on_progress=_progress,
        )
    except (FFmpegError, RuntimeError) as exc:
        _fail(str(exc))
        return

    console.print(
        f"\n[green]配音对齐完成[/green] {len(result.clips)} 段配音，"
        f"共 {result.total_duration():.1f}s"
    )
    if not no_render:
        console.print(f"  成片：{project.out_video}")
    console.print(f"  字幕已按真实配音时长重排：{project.out_srt}")
    _print_warnings(result.warnings)


@app.command("schema")
def cmd_schema(
    name: str = typer.Argument(..., help="analysis | script | edl | task | ingest"),
) -> None:
    """打印对应文件的 JSON Schema。"""
    try:
        schema = models_schema(name)
    except KeyError as exc:
        _fail(str(exc).strip("'"))
        return
    # 直接 print 而不走 Console，保证输出是干净的 JSON，可以管道给别的工具
    print(json.dumps(schema, ensure_ascii=False, indent=2))


@app.command("validate")
def cmd_validate(
    name: str = typer.Argument(..., help="analysis | script | edl"),
    project_name: str = _PROJECT_ARG,
) -> None:
    """校验 Claude 写的文件，输出可读的错误列表。"""
    from .validate import validate_run

    project, cfg = _load(project_name)
    try:
        result = validate_run(name, project, cfg)
    except KeyError as exc:
        _fail(str(exc).strip("'"))
        return

    color = "green" if result.ok else "red"
    console.print(f"[{color}]{result.text()}[/{color}]" if result.ok else result.text())
    if not result.ok:
        raise typer.Exit(code=1)


def _optional_filter_rows() -> list[tuple[str, str, str]]:
    """检查几个可选滤镜在不在，缺了就说清楚影响什么、怎么办。

    这些滤镜取决于 ffmpeg 的编译选项，缺了不影响主流程，
    但会让某个功能用不了，提前讲清楚比出片时才报错好。

    返回：doctor 表格的行
    """
    from .ffmpeg import ffmpeg_has_filter

    checks = (
        ("烧字幕", "ass", 'libass；没有就用 --subs none，script.srt 照常输出'),
        ("HDR 转换", "zscale", 'libzimg；没有就在 config.toml 设 [ingest] hdr = "skip"'),
    )
    rows: list[tuple[str, str, str]] = []
    for label, filter_name, note in checks:
        if ffmpeg_has_filter(filter_name):
            rows.append((label, "可用", "ok"))
        else:
            rows.append((label, f"不可用（缺 {filter_name}）", f"这份 ffmpeg 没编 {note}"))
    return rows


@app.command("doctor")
def cmd_doctor() -> None:
    """检查运行环境：Python、FFmpeg、依赖、配置。"""
    rows: list[tuple[str, str, str]] = []

    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    rows.append(("Python", version, "ok" if sys.version_info >= (3, 11) else "需要 3.11+"))

    try:
        ffmpeg_require_binaries()
        rows.append(("FFmpeg", "已安装", "ok"))
        rows += _optional_filter_rows()
    except FFmpegError as exc:
        rows.append(("FFmpeg", "缺失", str(exc)))

    for module, label in (
        ("cv2", "OpenCV"),
        ("scenedetect", "PySceneDetect"),
        ("pydantic", "Pydantic"),
    ):
        try:
            __import__(module)
            rows.append((label, "已安装", "ok"))
        except ImportError:
            rows.append((label, "缺失", "pip install -e ."))

    try:
        cfg = config_load()
        rows.append(("配置", f"mode = {cfg.run.mode}", "ok"))
        rows.append(("素材目录", cfg.run.projects_dir, "ok"))
    except ConfigError as exc:
        rows.append(("配置", "有问题", str(exc)))

    table = Table("项目", "状态", "说明")
    for name, state, note in rows:
        table.add_row(name, state, escape(note))
    console.print(table)


@app.command("version")
def cmd_version() -> None:
    """打印版本号。"""
    console.print(f"autocut {__version__}")


def main() -> None:
    """入口函数，供 python -m autocut.cli 使用。"""
    app()


if __name__ == "__main__":
    main()
