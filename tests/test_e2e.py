"""端到端：用合成素材把六步走完，确认真的出得来一条片子。

需要 ffmpeg；没有 ffmpeg 时整个文件跳过。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from autocut.config import Config
from autocut.ffmpeg import ffmpeg_probe
from autocut.paths import ProjectPaths
from autocut.pipeline import pipeline_draft_local, pipeline_prepare
from autocut.plan import plan_validate
from autocut.render import render_run
from autocut.review import review_build
from autocut.validate import validate_analysis, validate_edl, validate_script
from tests.conftest import needs_ffmpeg

pytestmark = needs_ffmpeg


@pytest.fixture
def prepared(
    project: ProjectPaths, fast_cfg: Config, sample_clips: list[Path]
) -> tuple[ProjectPaths, Config]:
    """跑完 prepare 的项目。"""
    pipeline_prepare(project, fast_cfg)
    return project, fast_cfg


def test_ingest_normalizes_every_clip(prepared: tuple[ProjectPaths, Config]) -> None:
    project, cfg = prepared
    from autocut.ingest import ingest_load

    manifest = ingest_load(project)
    assert len(manifest.clips) == 3

    for clip in manifest.clips:
        proxy = project.abs(clip.proxy)
        assert proxy.is_file(), f"{clip.file} 没有代理文件"

        info = ffmpeg_probe(proxy, cfg.ingest)
        # 横屏、竖屏、无音轨三种素材都要变成同一规格的竖屏
        assert (info.width, info.height) == (cfg.ingest.width, cfg.ingest.height)
        assert info.has_audio, f"{clip.file} 的代理文件缺音轨"


def test_prepare_writes_tasks_and_frames(prepared: tuple[ProjectPaths, Config]) -> None:
    project, _ = prepared
    from autocut.analyze import analyze_load_tasks

    tasks = analyze_load_tasks(project)
    assert len(tasks) == 3

    for task in tasks:
        assert task.shots
        for shot in task.shots:
            assert shot.frames
            for frame in shot.frames:
                assert project.abs(frame.path).is_file()


def test_filename_description_reaches_task_file(prepared: tuple[ProjectPaths, Config]) -> None:
    project, _ = prepared
    from autocut.analyze import analyze_load_tasks

    descriptions = {t.description for t in analyze_load_tasks(project)}
    assert "超市门口 推车进门" in descriptions
    assert "收银台排队" in descriptions


def test_full_draft_run_produces_video(prepared: tuple[ProjectPaths, Config]) -> None:
    project, cfg = prepared

    analysis, script, edl = pipeline_draft_local(project, cfg)
    assert plan_validate(edl, script, analysis, cfg.plan) == []

    # 三个文件都要能过自己的校验
    assert validate_analysis(project, cfg).ok
    assert validate_script(project, cfg).ok
    assert validate_edl(project, cfg).ok

    review_build(project, script, analysis, edl, cfg, with_preview=True)
    assert project.review_script_md.is_file()
    assert project.review_plan_md.is_file()
    assert project.review_preview.is_file()

    result = render_run(project, cfg)
    assert project.out_video.is_file()
    assert project.out_srt.is_file()
    assert project.out_script_md.is_file()
    assert project.out_edl.is_file()

    info = ffmpeg_probe(project.out_video, cfg.ingest)
    assert (info.width, info.height) == (cfg.ingest.width, cfg.ingest.height)
    # 成片时长要和 EDL 算出来的对得上
    assert info.duration == pytest.approx(result.duration, abs=0.6)


def test_script_md_edit_is_picked_up_by_render(prepared: tuple[ProjectPaths, Config]) -> None:
    project, cfg = prepared
    analysis, script, edl = pipeline_draft_local(project, cfg)
    review_build(project, script, analysis, edl, cfg, with_preview=False)

    original = project.review_script_md.read_text(encoding="utf-8")
    edited = original.replace(script.segments[0].text, "改过的第一段文字")
    assert edited != original
    project.review_script_md.write_text(edited, encoding="utf-8")

    result = render_run(project, cfg)
    assert 1 in result.changed_segments
    assert "改过的第一段文字" in project.out_script_md.read_text(encoding="utf-8")
    assert "改过的第一段文字" in project.out_srt.read_text(encoding="utf-8")


def test_subtitles_none_still_writes_srt(prepared: tuple[ProjectPaths, Config]) -> None:
    from dataclasses import replace

    project, cfg = prepared
    pipeline_draft_local(project, cfg)

    no_subs = replace(cfg, render=replace(cfg.render, subtitles="none"))
    render_run(project, no_subs)

    assert project.out_video.is_file()
    assert project.out_srt.is_file(), "不烧字幕时也要输出 script.srt"


def test_xfade_transition_renders(prepared: tuple[ProjectPaths, Config]) -> None:
    from dataclasses import replace

    project, cfg = prepared
    xfade_cfg = replace(cfg, render=replace(cfg.render, transition="xfade"))
    pipeline_draft_local(project, xfade_cfg)
    render_run(project, xfade_cfg)
    assert project.out_video.is_file()


def test_prepare_reuses_proxies_on_second_run(prepared: tuple[ProjectPaths, Config]) -> None:
    project, cfg = prepared
    from autocut.ingest import ingest_load

    before = {p.name: p.stat().st_mtime for p in project.proxy_dir.glob("*.mp4")}
    assert before

    pipeline_prepare(project, cfg)
    after = {p.name: p.stat().st_mtime for p in project.proxy_dir.glob("*.mp4")}

    # 素材没变，代理文件不该被重新转码
    assert before == after
    assert len(ingest_load(project).clips) == 3


def test_force_rebuilds_proxies(prepared: tuple[ProjectPaths, Config]) -> None:
    project, cfg = prepared
    for p in project.proxy_dir.glob("*.mp4"):
        p.unlink()

    pipeline_prepare(project, cfg, force=True)
    assert list(project.proxy_dir.glob("*.mp4"))
