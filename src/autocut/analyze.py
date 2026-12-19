"""analyze：画面理解的本地部分。

本模块只做机器能算准的事：
    1. PySceneDetect 把每个片段切成镜头
    2. 每个镜头取首、中、尾最多 3 帧，缩图存到 cache/frames/
    3. 用拉普拉斯方差打模糊分，用帧差估计抖动

语义字段（summary、tags、role、usable、focus_x）由 AI 填：
Agent 模式下 Claude Code 读 work/tasks/*.json 后自己写 analysis.json，
API 模式下由 llm/ 下的 provider 填。

依赖：config、paths、models、ffmpeg、ingest。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import AnalyzeConfig, Config
from .ffmpeg import ffmpeg_extract_frame
from .models import (
    AnalyzedClip,
    Analysis,
    ClipMedia,
    FrameRef,
    IngestManifest,
    Shot,
    ShotMetrics,
    ShotRole,
    ShotTask,
    ShotTaskShot,
    models_dump_json,
)
from .paths import ProjectPaths

# 归一化用对数刻度，不用线性。
#
# 原因是实测出来的：圣诞市场的夜景素材，拉普拉斯方差落在 21–67 之间，
# 线性除以 500 的话七段全挤在 0.87–0.96，看着像"全糊"，实际画面是清楚的，
# 而且彼此分不开；帧差除以 40 则有两段直接爆到 1.0，排片拿它排不出先后。
# 对数刻度把同一批素材拉开到 0.45–0.60 和 0.57–0.80，且不再触顶。
#
# 这两个参考值是"好到顶"的量级，不是"典型值"：白天手持的清晰素材方差轻松过千，
# 留足余量才不会在光线好的素材上又挤成一团。
_SHARP_VARIANCE = 2000.0
_SHAKE_SCALE = 120.0

# 算抖动分时在镜头里取几帧
_SHAKE_SAMPLES = 8

# 可用区间默认从镜头两端各缩进多少秒：开头常有晃动和对焦
_USABLE_PAD = 0.3

ProgressFn = Callable[[int, int, str], None]


class AnalyzeError(RuntimeError):
    """analyze 阶段的可读错误。"""


def _detect_cuts(proxy: Path, cfg: AnalyzeConfig, duration: float) -> list[tuple[float, float]]:
    """用 PySceneDetect 把一个代理文件切成镜头时间段。

    参数：
        proxy:    代理文件
        cfg:      analyze 配置（阈值、最短镜头）
        duration: 代理文件时长，用于兜底
    返回：[(start, end), ...]，至少一段
    """
    # 延迟 import：PySceneDetect 启动有一两百毫秒开销，没必要在 CLI 启动时付
    from scenedetect import ContentDetector, detect

    try:
        scenes = detect(str(proxy), ContentDetector(threshold=cfg.scene_threshold))
    except Exception as exc:  # PySceneDetect 的异常类型不稳定，统一降级为整段
        raise AnalyzeError(f"镜头切分失败 {proxy.name}：{exc}") from exc

    spans = [(_timecode_seconds(s), _timecode_seconds(e)) for s, e in scenes]
    if not spans:
        # 空镜素材常常整段没有切点，这是正常情况，不是错误
        return [(0.0, duration)]

    return _merge_short_spans(spans, cfg.min_shot_len, duration)


def _timecode_seconds(timecode: Any) -> float:
    """把 PySceneDetect 的 FrameTimecode 转成秒。

    0.7 起 get_seconds() 被 seconds 属性取代，这里兼容两种版本。
    """
    value = getattr(timecode, "seconds", None)
    return float(value) if value is not None else float(timecode.get_seconds())


def _merge_short_spans(
    spans: list[tuple[float, float]],
    min_len: float,
    duration: float,
) -> list[tuple[float, float]]:
    """把短于 min_len 的镜头合并进相邻镜头，避免产生用不了的碎片。"""
    merged: list[list[float]] = []
    for start, end in spans:
        # 新来的这段太短，或上一段还没攒够长度，都并进上一段
        too_short = (end - start) < min_len
        prev_too_short = bool(merged) and (merged[-1][1] - merged[-1][0]) < min_len
        if merged and (too_short or prev_too_short):
            merged[-1][1] = end
        else:
            merged.append([start, end])

    # 最后一段仍然太短就并回上一段
    if len(merged) > 1 and (merged[-1][1] - merged[-1][0]) < min_len:
        merged[-2][1] = merged[-1][1]
        merged.pop()

    # 收口：末尾不超过素材时长，且每段至少 0.1 秒（素材本身极短时以素材为准）
    merged[-1][1] = min(merged[-1][1], duration)
    if merged[-1][1] - merged[-1][0] < 0.1:
        merged[-1][0] = max(0.0, merged[-1][1] - 0.1)
    return [(round(s, 3), round(e, 3)) for s, e in merged]


def _frame_times(start: float, end: float, count: int) -> list[float]:
    """在镜头内均匀取 count 个时间点（首、中、尾），避开两端 0.1 秒。"""
    span = end - start
    if count <= 1 or span <= 0.3:
        return [round(start + span / 2, 3)]

    pad = min(0.1, span / 10)
    lo, hi = start + pad, end - pad
    step = (hi - lo) / (count - 1)
    return [round(lo + step * i, 3) for i in range(count)]


def _require_cv2() -> Any:
    """延迟 import OpenCV：只有算质量分才需要它，缺了就给出安装命令。

    返回：cv2 模块
    抛出：AnalyzeError（没装 OpenCV）
    """
    try:
        import cv2
    except ImportError as exc:
        raise AnalyzeError(
            "没装 OpenCV，算不了模糊分和抖动分。请运行：pip install -e ."
        ) from exc
    return cv2


def _log_score(value: float, reference: float) -> float:
    """把一个非负测量值压到 0..1，用对数刻度。

    线性归一化在这里不好用：真实素材的量级跨度很大，暗光场景集中在低端、
    挤成一团分不开，亮场景又很容易触顶。对数刻度两头都留得住区分度。

    参数：
        value:     测量值（拉普拉斯方差、帧差等），负数按 0 处理
        reference: 映射到 1.0 的参考量级
    返回：0..1 的分数

    >>> round(_log_score(0.0, 100.0), 3)
    0.0
    >>> _log_score(100.0, 100.0)
    1.0
    """
    if reference <= 0:
        raise ValueError("reference 必须大于 0")
    return min(math.log1p(max(value, 0.0)) / math.log1p(reference), 1.0)


def _read_gray(cv2: Any, cap: Any, time_s: float) -> Any:
    """从已打开的视频里读某个时间点的灰度帧，读不到返回 None。"""
    cap.set(cv2.CAP_PROP_POS_MSEC, time_s * 1000.0)
    ok, frame = cap.read()
    if not ok or frame is None:
        return None
    return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)


def analyze_shot_metrics(proxy: Path, start: float, end: float) -> ShotMetrics:
    """算一个镜头的模糊分和抖动分。

    模糊分用拉普拉斯方差：方差越小越模糊，归一化后 0 清晰、1 模糊。
    抖动分用相邻采样帧的平均绝对差：差异越大越抖。

    参数：
        proxy: 代理文件
        start: 镜头起点（秒）
        end:   镜头终点（秒）
    返回：ShotMetrics
    抛出：AnalyzeError（视频打不开）
    """
    cv2 = _require_cv2()
    import numpy as np

    cap = cv2.VideoCapture(str(proxy))
    if not cap.isOpened():
        raise AnalyzeError(f"OpenCV 打不开 {proxy.name}")

    try:
        times = _frame_times(start, end, _SHAKE_SAMPLES)
        grays = [g for g in (_read_gray(cv2, cap, t) for t in times) if g is not None]
        if not grays:
            # 读不到帧时给中性分，不要让整条流水线因为一个坏镜头停下
            return ShotMetrics(blur=0.5, shake=0.5)

        variances = [float(cv2.Laplacian(g, cv2.CV_64F).var()) for g in grays]
        # 取最清楚的那一帧代表这个镜头：镜头里总有几帧在对焦或晃
        blur = 1.0 - _log_score(max(variances), _SHARP_VARIANCE)

        if len(grays) >= 2:
            diffs = [
                float(np.mean(cv2.absdiff(grays[i - 1], grays[i])))
                for i in range(1, len(grays))
            ]
            shake = _log_score(float(np.mean(diffs)), _SHAKE_SCALE)
        else:
            shake = 0.0

        return ShotMetrics(blur=round(blur, 3), shake=round(shake, 3))
    finally:
        cap.release()


def analyze_extract_frames(
    project: ProjectPaths,
    proxy: Path,
    shot_id: str,
    times: list[float],
    cfg: AnalyzeConfig,
) -> list[FrameRef]:
    """抽出镜头的关键帧并缩图落盘。

    参数：
        project: 项目路径
        proxy:   代理文件
        shot_id: 镜头 id，用来命名图片
        times:   时间点列表
        cfg:     analyze 配置（缩放短边）
    返回：FrameRef 列表，路径是相对项目根目录的
    抛出：FFmpegError
    """
    frames: list[FrameRef] = []
    for i, t in enumerate(times, start=1):
        dst = project.frames_dir / f"{shot_id}_{i}.jpg"
        if not dst.is_file():
            ffmpeg_extract_frame(proxy, t, dst, cfg.frame_short_side)
        frames.append(FrameRef(path=project.rel(dst), time=t))
    return frames


def analyze_local_shots(
    project: ProjectPaths,
    clip: ClipMedia,
    cfg: Config,
) -> tuple[list[Shot], list[ShotTaskShot]]:
    """对一个片段做完整的本地分析。

    参数：
        project: 项目路径
        clip:    ingest 得到的片段信息
        cfg:     全部配置
    返回：(Shot 列表（语义字段留空）, 任务文件用的 ShotTaskShot 列表)
    抛出：AnalyzeError、FFmpegError
    """
    proxy = project.abs(clip.proxy)
    if not proxy.is_file():
        raise AnalyzeError(f"代理文件丢失：{proxy}，请运行 autocut prepare --force")

    spans = _detect_cuts(proxy, cfg.analyze, clip.duration)
    shots: list[Shot] = []
    task_shots: list[ShotTaskShot] = []

    for i, (start, end) in enumerate(spans, start=1):
        shot_id = f"{clip.clip_id}_s{i}"
        metrics = analyze_shot_metrics(proxy, start, end)

        # 任务文件里只放 agent_frames_per_shot 张，省 Claude 的订阅额度；
        # 本地仍然按 frames_per_shot 抽好，API 模式和重排时可以直接用。
        all_times = _frame_times(start, end, cfg.analyze.frames_per_shot)
        frames = analyze_extract_frames(project, proxy, shot_id, all_times, cfg.analyze)
        shown = _pick_frames(frames, cfg.analyze.agent_frames_per_shot)

        shots.append(
            Shot(
                shot_id=shot_id,
                start=start,
                end=end,
                blur=metrics.blur,
                shake=metrics.shake,
            )
        )
        task_shots.append(
            ShotTaskShot(
                shot_id=shot_id,
                start=start,
                end=end,
                blur=metrics.blur,
                shake=metrics.shake,
                frames=shown,
            )
        )

    return shots, task_shots


def _pick_frames(frames: list[FrameRef], count: int) -> list[FrameRef]:
    """从已抽好的帧里挑 count 张给 AI 看：优先首尾，只要一张就取中间。"""
    if count >= len(frames):
        return frames
    if count <= 1:
        return [frames[len(frames) // 2]]
    if count == 2:
        return [frames[0], frames[-1]]
    step = (len(frames) - 1) / (count - 1)
    return [frames[round(step * i)] for i in range(count)]


def analyze_prepare(
    project: ProjectPaths,
    manifest: IngestManifest,
    cfg: Config,
    on_progress: ProgressFn | None = None,
) -> list[ShotTask]:
    """做完所有本地分析，并把任务文件写进 work/tasks/。

    参数：
        project:     项目路径
        manifest:    ingest 结果
        cfg:         全部配置
        on_progress: 进度回调
    返回：ShotTask 列表
    抛出：AnalyzeError、FFmpegError
    """
    project.make_dirs()
    # 清掉上次的任务文件，避免素材减少后残留旧片段
    for old in project.tasks_dir.glob("*.json"):
        old.unlink()

    tasks: list[ShotTask] = []
    total = len(manifest.clips)
    for i, clip in enumerate(manifest.clips, start=1):
        if on_progress is not None:
            on_progress(i, total, clip.file)

        _, task_shots = analyze_local_shots(project, clip, cfg)
        task = ShotTask(
            clip_id=clip.clip_id,
            file=clip.file,
            order=clip.order,
            description=clip.description,
            duration=clip.duration,
            shots=task_shots,
        )
        models_dump_json(task, project.tasks_dir / f"{clip.clip_id}.json")
        tasks.append(task)

    return tasks


def analyze_load_tasks(project: ProjectPaths) -> list[ShotTask]:
    """读回 work/tasks/ 下所有任务文件，按 clip_id 排序。

    参数：
        project: 项目路径
    返回：ShotTask 列表
    抛出：AnalyzeError（目录为空，提示先跑 prepare）
    """
    from .models import models_load_json

    files = sorted(project.tasks_dir.glob("*.json"))
    if not files:
        raise AnalyzeError(
            f"{project.tasks_dir} 下没有任务文件，请先运行：autocut prepare {project.root.name}"
        )
    return [models_load_json(ShotTask, p) for p in files]


def analyze_draft_analysis(
    manifest: IngestManifest,
    tasks: list[ShotTask],
) -> Analysis:
    """用纯本地信息拼一份 analysis.json 草稿，不调用任何 AI。

    语义字段用文件名描述兜底：summary 取文件名描述，usable 取镜头两端缩进后的区间，
    role 一律 detail。它的用处是让流水线在没有 AI 的情况下也能端到端跑通
    （自测、`--draft`、以及 AI 失败时的降级路径），正式出片仍应由 AI 填。

    参数：
        manifest: ingest 结果
        tasks:    prepare 产出的任务文件
    返回：Analysis
    抛出：AnalyzeError（任务文件和 ingest 结果对不上）
    """
    clips: list[AnalyzedClip] = []
    for task in tasks:
        clip = manifest.clip_by_id(task.clip_id)
        if clip is None:
            raise AnalyzeError(f"任务文件里的片段 «{task.clip_id}» 在 ingest.json 里找不到")

        shots: list[Shot] = []
        for i, ts in enumerate(task.shots):
            span = ts.end - ts.start
            pad = min(_USABLE_PAD, max(span / 6, 0.0))
            role = ShotRole.OPENING if (i == 0 and task is tasks[0]) else ShotRole.DETAIL
            shots.append(
                Shot(
                    shot_id=ts.shot_id,
                    start=ts.start,
                    end=ts.end,
                    usable=[(round(ts.start + pad, 3), round(ts.end - pad, 3))],
                    summary=task.description,
                    tags=task.description.split(),
                    role=[role],
                    focus_x=0.5,
                    blur=ts.blur,
                    shake=ts.shake,
                )
            )

        clips.append(
            AnalyzedClip(
                clip_id=clip.clip_id,
                file=clip.file,
                order=clip.order,
                description=clip.description,
                duration=clip.duration,
                shots=shots,
            )
        )

    return Analysis(clips=clips)


def analyze_merge_ai(
    manifest: IngestManifest,
    tasks: list[ShotTask],
    semantics: dict[str, dict],
) -> Analysis:
    """把 AI 返回的语义字段合并进本地分析结果。

    本地算出的 start / end / blur / shake 永远以本地为准，AI 改不了；
    AI 只能填 summary / tags / role / usable / focus_x。

    参数：
        manifest:  ingest 结果
        tasks:     prepare 产出的任务文件
        semantics: shot_id → {"summary":…, "tags":…, "role":…, "usable":…, "focus_x":…}
    返回：Analysis
    抛出：AnalyzeError
    """
    draft = analyze_draft_analysis(manifest, tasks)

    for clip in draft.clips:
        for shot in clip.shots:
            got = semantics.get(shot.shot_id)
            if not got:
                continue
            if got.get("summary"):
                shot.summary = str(got["summary"])
            if got.get("tags"):
                shot.tags = [str(t) for t in got["tags"]]
            if got.get("role"):
                shot.role = [ShotRole(r) for r in got["role"]]
            if got.get("focus_x") is not None:
                shot.focus_x = min(max(float(got["focus_x"]), 0.0), 1.0)
            usable = got.get("usable")
            if usable:
                # 夹回镜头范围内，AI 偶尔会给出越界的区间
                clamped = [
                    (max(float(lo), shot.start), min(float(hi), shot.end))
                    for lo, hi in usable
                ]
                kept = [(round(lo, 3), round(hi, 3)) for lo, hi in clamped if hi - lo >= 0.3]
                if kept:
                    shot.usable = kept

    # 重新构造一次，让 Pydantic 再校验一遍合并后的结果
    return Analysis.model_validate(draft.model_dump())
