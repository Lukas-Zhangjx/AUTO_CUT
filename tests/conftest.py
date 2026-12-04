"""pytest 公共夹具：临时项目、合成测试素材、ffmpeg 可用性判断。"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from autocut.config import Config, IngestConfig, RunConfig, config_load
from autocut.paths import ProjectPaths

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None

needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="需要 ffmpeg / ffprobe")


@pytest.fixture
def cfg() -> Config:
    """仓库默认配置。"""
    return config_load()


@pytest.fixture
def project(tmp_path: Path) -> ProjectPaths:
    """一个空的临时项目，目录都建好了。"""
    p = ProjectPaths(root=tmp_path / "proj")
    p.make_dirs()
    return p


def can_burn_subtitles() -> bool:
    """这台机器上的 ffmpeg 能不能烧字幕。

    烧字幕要 libass，而不是每份构建都编了它
    （Homebrew 的 ffmpeg 9.1 就没有，连 subtitles / drawtext 一起缺）。
    """
    if not HAS_FFMPEG:
        return False
    from autocut.ffmpeg import ffmpeg_has_filter

    return ffmpeg_has_filter("ass")


@pytest.fixture
def fast_cfg(cfg: Config) -> Config:
    """把分辨率压小的配置，让测试里的转码快一些。

    字幕是否烧进画面跟着当前 ffmpeg 的能力走：没有 libass 就不烧，
    免得测的是环境而不是代码。script.srt 两种情况下都会输出。
    """
    from dataclasses import replace

    return replace(
        cfg,
        run=RunConfig(mode="agent", projects_dir=str(cfg.run.projects_dir)),
        ingest=replace(
            cfg.ingest,
            width=180,
            height=320,
            fps=15,
            transcode_timeout=120,
        ),
        render=replace(
            cfg.render,
            subtitles="burn" if can_burn_subtitles() else "none",
        ),
    )


@pytest.fixture
def sample_clips(project: ProjectPaths) -> list[Path]:
    """往 clips/ 里放 3 段合成素材：竖屏、横屏、无音轨。

    需要 ffmpeg；没有就跳过用到它的测试。
    """
    if not HAS_FFMPEG:
        pytest.skip("需要 ffmpeg 生成测试素材")

    from autocut.ffmpeg import ffmpeg_make_test_clip

    specs = [
        ("01_超市门口_推车进门.mp4", 4.0, 360, 640, True),
        ("02_黄油货架_价格牌特写.mp4", 5.0, 640, 360, True),
        ("收银台排队.mp4", 3.0, 360, 640, False),
    ]
    out: list[Path] = []
    for name, duration, w, h, audio in specs:
        dst = project.clips / name
        ffmpeg_make_test_clip(
            dst=dst,
            duration=duration,
            width=w,
            height=h,
            label=name.split("_")[0],
            fps=15,
            with_audio=audio,
        )
        out.append(dst)
    return out
