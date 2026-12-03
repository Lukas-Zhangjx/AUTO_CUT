"""ingest：导入与标准化。

扫描 clips/，读取媒体信息，解析文件名里的序号和描述，
把所有素材统一转成 1080×1920 / 30fps / H.264 / SDR 的竖屏代理文件。
后面所有步骤只读代理文件，原始文件不改动。

依赖：config、paths、models、ffmpeg、cache。不依赖其他流水线模块。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from .cache import cache_file_hash
from .config import Config
from .ffmpeg import ffmpeg_make_proxy, ffmpeg_probe, ffmpeg_require_binaries
from .models import Analysis, ClipMedia, IngestManifest, models_dump_json, models_load_json
from .paths import ProjectPaths, paths_find_clips

# 文件名开头的序号：01_ / 1- / 02 空格。
# 分隔符故意不含小数点：否则 "9.9 欧的黄油" 会被当成序号 9 加描述 "9 欧的黄油"。
_ORDER_RE = re.compile(r"^(\d{1,3})[\s_\-]+(.*)$")

# 进度回调：(当前序号, 总数, 文件名) → None
ProgressFn = Callable[[int, int, str], None]


class IngestError(RuntimeError):
    """ingest 阶段的可读错误。"""


def ingest_parse_filename(stem: str) -> tuple[int | None, str]:
    """从文件名（不含扩展名）解析出序号和描述。

    参数：
        stem: 文件名主干，如 "02_黄油货架_价格牌特写"
    返回：(序号或 None, 描述)；描述里的下划线和连字符换成空格

    >>> ingest_parse_filename("02_黄油货架_价格牌特写")
    (2, '黄油货架 价格牌特写')
    >>> ingest_parse_filename("收银台排队")
    (None, '收银台排队')
    """
    match = _ORDER_RE.match(stem)
    if match:
        order = int(match.group(1))
        rest = match.group(2)
    else:
        order = None
        rest = stem

    description = re.sub(r"[\s_\-]+", " ", rest).strip()
    return order, (description or stem)


def _proxy_name(clip_id: str, source_hash: str) -> str:
    """代理文件名带上源文件 hash，换了素材自然不会命中旧代理。"""
    return f"{clip_id}_{source_hash}.mp4"


def ingest_run(
    project: ProjectPaths,
    cfg: Config,
    force: bool = False,
    on_progress: ProgressFn | None = None,
) -> IngestManifest:
    """导入 clips/ 下所有素材并转出代理文件。

    参数：
        project:     项目路径
        cfg:         全部配置
        force:       True 时忽略已有代理文件，全部重转
        on_progress: 进度回调，(i, total, 文件名)
    返回：IngestManifest，同时写入 work/ingest.json
    抛出：IngestError（clips/ 为空）、FFmpegError（转码失败）
    """
    ffmpeg_require_binaries()
    project.make_dirs()

    files = paths_find_clips(project)
    if not files:
        raise IngestError(
            f"{project.clips} 里没有素材。支持 .mp4 / .mov / .m4v，"
            f"文件名就是片段描述，例如 01_Lidl门口_推车进门.mp4"
        )

    # 旧 manifest 用来判断哪些片段可以跳过转码
    previous: dict[str, ClipMedia] = {}
    if project.ingest_json.is_file() and not force:
        try:
            old = models_load_json(IngestManifest, project.ingest_json)
            previous = {c.file: c for c in old.clips}
        except Exception:
            # 旧文件格式变了就当没有，重新来一遍，不让它阻塞流水线
            previous = {}

    clips: list[ClipMedia] = []
    total = len(files)
    for i, path in enumerate(files, start=1):
        if on_progress is not None:
            on_progress(i, total, path.name)

        clip_id = f"c{i:02d}"
        order, description = ingest_parse_filename(path.stem)
        source_hash = cache_file_hash(path)
        proxy = project.proxy_dir / _proxy_name(clip_id, source_hash)

        old = previous.get(path.name)
        reusable = (
            not force
            and old is not None
            and old.source_hash == source_hash
            and project.abs(old.proxy).is_file()
        )
        if reusable and old is not None:
            # 素材没变就直接沿用上次的结果，连 ffprobe 都不用再跑
            clips.append(old.model_copy(update={"clip_id": clip_id, "order": order,
                                                "description": description}))
            continue

        info = ffmpeg_probe(path, cfg.ingest)
        if not proxy.is_file():
            ffmpeg_make_proxy(path, proxy, info, cfg.ingest)

        proxy_info = ffmpeg_probe(proxy, cfg.ingest)
        clips.append(
            ClipMedia(
                clip_id=clip_id,
                file=path.name,
                order=order,
                description=description,
                duration=round(proxy_info.duration, 3),
                source_width=info.display_width,
                source_height=info.display_height,
                source_fps=round(info.fps, 3),
                rotation=info.rotation,
                is_hdr=info.is_hdr,
                proxy=project.rel(proxy),
                source_hash=source_hash,
            )
        )

    manifest = IngestManifest(
        width=cfg.ingest.width,
        height=cfg.ingest.height,
        fps=cfg.ingest.fps,
        clips=clips,
    )
    models_dump_json(manifest, project.ingest_json)
    return manifest


def ingest_load(project: ProjectPaths) -> IngestManifest:
    """读取已有的 work/ingest.json。

    参数：
        project: 项目路径
    返回：IngestManifest
    抛出：IngestError（文件不存在，提示先跑哪一步）
    """
    if not project.ingest_json.is_file():
        raise IngestError(f"还没有 {project.ingest_json.name}，请先运行：autocut prepare {project.root.name}")
    return models_load_json(IngestManifest, project.ingest_json)


def ingest_proxy_path(project: ProjectPaths, manifest: IngestManifest, clip_id: str) -> Path:
    """取某个片段的代理文件绝对路径。

    参数：
        project:  项目路径
        manifest: ingest 结果
        clip_id:  片段 id
    返回：代理文件路径
    抛出：IngestError（片段不存在或代理文件丢了）
    """
    clip = manifest.clip_by_id(clip_id)
    if clip is None:
        raise IngestError(f"ingest.json 里没有片段 «{clip_id}»")
    path = project.abs(clip.proxy)
    if not path.is_file():
        raise IngestError(f"代理文件丢失：{path}，请运行 autocut prepare --force 重建")
    return path


def ingest_proxy_map(
    project: ProjectPaths,
    analysis: Analysis,
    manifest: IngestManifest | None = None,
) -> dict[str, Path]:
    """拼出 shot_id → 代理文件路径的映射，供 review 和 render 定位素材。

    参数：
        project:  项目路径
        analysis: 镜头清单
        manifest: ingest 结果；为 None 时自己读 work/ingest.json
    返回：{shot_id: 代理文件绝对路径}
    抛出：IngestError（片段对不上或代理文件丢失）
    """
    manifest = manifest or ingest_load(project)
    mapping: dict[str, Path] = {}
    for clip in analysis.clips:
        media = manifest.clip_by_id(clip.clip_id)
        if media is None:
            raise IngestError(f"ingest.json 里没有片段 «{clip.clip_id}»，请重跑 autocut prepare")
        proxy = project.abs(media.proxy)
        if not proxy.is_file():
            raise IngestError(f"代理文件丢失：{proxy}，请运行 autocut prepare --force")
        for shot in clip.shots:
            mapping[shot.shot_id] = proxy
    return mapping
