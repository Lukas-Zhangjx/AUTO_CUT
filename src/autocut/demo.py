"""demo：生成一个带合成素材的示例项目。

用途有两个：
    1. 没素材时先试跑一遍流水线，确认环境是通的
    2. CI 里需要一批确定的素材来跑端到端

合成素材故意覆盖三种麻点：竖屏、横屏（要裁成 9:16）、无音轨（要补静音）。

依赖：config、paths、ffmpeg。不依赖其他流水线模块。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .config import Config
from .ffmpeg import ffmpeg_make_test_clip, ffmpeg_require_binaries
from .paths import ProjectPaths, paths_create_project

ProgressFn = Callable[[int, int, str], None]


@dataclass(frozen=True)
class _ClipSpec:
    """一段合成素材的规格。"""

    filename: str
    duration: float
    width: int
    height: int
    with_audio: bool


# 文件名就是片段描述，所以这里也按真实命名习惯写
_CLIPS = (
    _ClipSpec("01_超市门口_推车进门.mp4", 5.0, 720, 1280, True),
    _ClipSpec("02_黄油货架_价格牌特写.mp4", 6.0, 1280, 720, True),   # 横屏，要裁
    _ClipSpec("03_Aldi同款黄油_对比.mp4", 5.0, 720, 1280, False),    # 没音轨，要补静音
    _ClipSpec("收银台排队.mp4", 4.0, 720, 1280, True),               # 没序号
)

_BRIEF = """主题：德国超市一周比价，Lidl vs Aldi
想讲的点：黄油差了 30 分；收银员语速特别快
风格：自嘲
目标时长：30 秒
"""


def demo_create_project(
    name: str,
    cfg: Config,
    on_progress: ProgressFn | None = None,
) -> ProjectPaths:
    """建一个示例项目，往 clips/ 里放 4 段合成素材，并写好 brief.txt。

    参数：
        name:        项目名
        cfg:         全部配置（只用 projects_dir）
        on_progress: 进度回调，(当前, 总数, 文件名)
    返回：ProjectPaths
    抛出：FileExistsError（同名项目已存在）、FFmpegError（缺 ffmpeg 或生成失败）
    """
    ffmpeg_require_binaries()

    project = paths_create_project(name, cfg.run.projects_dir)
    project.brief.write_text(_BRIEF, encoding="utf-8")

    total = len(_CLIPS)
    for i, spec in enumerate(_CLIPS, start=1):
        if on_progress is not None:
            on_progress(i, total, spec.filename)
        ffmpeg_make_test_clip(
            dst=project.clips / spec.filename,
            duration=spec.duration,
            width=spec.width,
            height=spec.height,
            # 画面上烧个编号，肉眼就能看出成片里镜头的先后
            label=spec.filename.split("_")[0].removesuffix(".mp4"),
            fps=30,
            with_audio=spec.with_audio,
        )

    return project


def demo_clip_count() -> int:
    """示例项目会生成几段素材。"""
    return len(_CLIPS)
