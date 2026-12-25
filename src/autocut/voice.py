"""voice：按真实配音时长重排画面。

流水线默认是「画面迁就估算的朗读时长」（每秒 4 个汉字）。真到配音的时候这个估算一定不准：
自己念有快有慢，剪映之类的 TTS 各个音色语速也不同，而且**不会**把语音拉伸去填满字幕格子。
于是声音和画面必然越走越偏。

本模块把关系反过来——画面迁就真实音频：

    1. 扫 voice/ 下按段号命名的音频（01.m4a、02.wav……）
    2. ffprobe 读出每段真实时长
    3. 把这些时长写回 script.json 的 est_duration
    4. 用 plan_autofix 按新时长等比伸缩每段的 cut，夹回可用区间
    5. render 时把这些音频按顺序拼成配音轨，原片环境声压到它下面

因为第 4 步保证了每段画面时长 == 该段音频时长，配音轨直接按顺序拼接就能对齐，
不需要补静音。

自己录音和用 TTS 走的是同一条路，区别只在音频哪来的。

依赖：config、paths、models、ffmpeg、script、plan。不依赖 llm。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .ffmpeg import ffmpeg_cut_audio, ffmpeg_detect_silence, ffmpeg_probe_duration
from .models import Analysis, Cut, Edl, EdlSegment, Script, ScriptSegment, Shot
from .paths import AUDIO_SUFFIXES, ProjectPaths
from .plan import plan_autofix, plan_validate
from .script import script_save

# 文件名里的段号：01.m4a、1.wav、seg03.mp3 都认
_SEG_NUMBER_RE = re.compile(r"(\d+)")


class VoiceError(RuntimeError):
    """voice 阶段的可读错误。"""


@dataclass(frozen=True)
class VoiceClip:
    """一段配音。"""

    seg_id: int
    path: Path
    duration: float


@dataclass(frozen=True)
class VoiceReflowResult:
    """一次回填的结果。"""

    clips: list[VoiceClip]
    script: Script
    edl: Edl
    missing: list[int]
    strained: list[int]
    warnings: list[str]

    def total_duration(self) -> float:
        """配音总时长。"""
        return sum(c.duration for c in self.clips)


def voice_scan(project: ProjectPaths, cfg: Config) -> list[VoiceClip]:
    """扫 voice/ 目录，读出每段配音的真实时长。

    文件名里的第一串数字就是段号，所以 `01.m4a`、`1.wav`、`seg_03.mp3` 都认得。
    同一段号有多个文件时按文件名排序取第一个，并在后面的校验里提示。

    参数：
        project: 项目路径
        cfg:     全部配置
    返回：按段号升序的 VoiceClip 列表
    抛出：VoiceError（目录不存在或一个音频都没有）、FFmpegError
    """
    if not project.voice.is_dir():
        raise VoiceError(
            f"没有 {project.voice} 目录。把配音按段号放进去，比如 01.m4a、02.m4a；"
            f"段号对应 review/script.md 里的段号"
        )

    found: dict[int, Path] = {}
    for path in sorted(project.voice.iterdir()):
        if not path.is_file() or path.suffix.lower() not in AUDIO_SUFFIXES:
            continue
        match = _SEG_NUMBER_RE.search(path.stem)
        if match is None:
            continue
        seg_id = int(match.group(1))
        found.setdefault(seg_id, path)

    if not found:
        raise VoiceError(
            f"{project.voice} 里没找到可用音频。支持 {'、'.join(AUDIO_SUFFIXES)}，"
            f"文件名要带段号，比如 01.m4a"
        )

    clips: list[VoiceClip] = []
    for seg_id in sorted(found):
        path = found[seg_id]
        duration = ffmpeg_probe_duration(path, cfg.voice.probe_timeout)
        clips.append(VoiceClip(seg_id=seg_id, path=path, duration=round(duration, 3)))
    return clips


def voice_utterances(
    track: Path,
    cfg: Config,
    expected: int | None = None,
) -> list[tuple[float, float]]:
    """把整条配音轨按停顿切成一句一句。

    不能按字幕时间码切：剪映这类工具按自然语速朗读，每句的实际长度和我们给的
    时间码对不上，照时间码切会把话截断。所以按静音找真实边界。

    参数：
        track:    整条配音轨
        cfg:      全部配置
        expected: 期望切出几句；给了就在数量对不上时抛错，消息里带调参建议
    返回：[(起点, 终点), ...]，每段是一句话
    抛出：VoiceError（一句都没找到，或数量和期望对不上）、FFmpegError
    """
    total = ffmpeg_probe_duration(track, cfg.voice.probe_timeout)
    silences = ffmpeg_detect_silence(
        track,
        noise_db=cfg.voice.silence_db,
        min_silence=cfg.voice.silence_min,
        timeout=cfg.voice.probe_timeout * 5,
    )

    # 静音段之间的部分就是说话的部分
    spans: list[tuple[float, float]] = []
    cursor = 0.0
    for lo, hi in silences:
        if lo - cursor > 0.05:
            spans.append((round(cursor, 3), round(lo, 3)))
        cursor = max(cursor, hi)
    if total - cursor > 0.05:
        spans.append((round(cursor, 3), round(total, 3)))

    if not spans:
        raise VoiceError(
            f"{track.name} 里没检测到说话的部分。可能整条都太安静，"
            f"把 config.toml 的 [voice] silence_db 调低一点（现在 {cfg.voice.silence_db}）"
        )

    if expected is not None and len(spans) != expected:
        raise VoiceError(
            f"{track.name} 切出 {len(spans)} 句，但稿子有 {expected} 段，对不上。\n"
            f"调 config.toml 的 [voice]：切多了就把 silence_min 调大"
            f"（现在 {cfg.voice.silence_min}s，句内换气被当成了停顿）；"
            f"切少了就把 silence_db 调高"
            f"（现在 {cfg.voice.silence_db}dB，句间停顿太轻没被认出来）。\n"
            f"或者直接按段号手工切成 01.m4a、02.m4a 放进 voice/。"
        )
    return spans


def voice_split_track(
    project: ProjectPaths,
    track: Path,
    script: Script,
    cfg: Config,
) -> list[VoiceClip]:
    """把整条配音轨切成按段号命名的文件，写进 voice/。

    剪映只能整条导出音轨，这个函数把它还原成一段一段，
    后面就和自己按段录音完全一样了。

    参数：
        project: 项目路径
        track:   整条配音轨
        script:  口播稿，段数要和切出来的句数一致
        cfg:     全部配置
    返回：切好的 VoiceClip 列表
    抛出：VoiceError、FFmpegError
    """
    if not track.is_file():
        raise VoiceError(f"找不到音轨文件：{track}")

    spans = voice_utterances(track, cfg, expected=len(script.segments))

    project.voice.mkdir(parents=True, exist_ok=True)
    for old in project.voice.iterdir():
        if old.is_file() and old.suffix.lower() in AUDIO_SUFFIXES:
            old.unlink()

    clips: list[VoiceClip] = []
    for seg, (start, end) in zip(script.segments, spans, strict=True):
        dst = project.voice / f"{seg.seg_id:02d}.m4a"
        # 前后各留一点，避免把字头字尾切掉
        pad = cfg.voice.split_pad
        ffmpeg_cut_audio(track, dst, max(start - pad, 0.0), end + pad)
        clips.append(
            VoiceClip(
                seg_id=seg.seg_id,
                path=dst,
                duration=round(ffmpeg_probe_duration(dst, cfg.voice.probe_timeout), 3),
            )
        )
    return clips


def voice_apply_durations(script: Script, clips: list[VoiceClip]) -> tuple[Script, list[int]]:
    """把真实音频时长写进口播稿的 est_duration。

    参数：
        script: 当前口播稿
        clips:  扫出来的配音
    返回：(更新后的 Script, 没有配音的段号)
    """
    by_seg = {c.seg_id: c for c in clips}
    segments: list[ScriptSegment] = []
    missing: list[int] = []

    for seg in script.segments:
        clip = by_seg.get(seg.seg_id)
        if clip is None:
            missing.append(seg.seg_id)
            segments.append(seg)
            continue
        segments.append(
            ScriptSegment(
                seg_id=seg.seg_id,
                text=seg.text,
                est_duration=clip.duration,
                visual_hint=seg.visual_hint,
                shot_id=seg.shot_id,
            )
        )

    updated = Script(
        title=script.title,
        style=script.style,
        chars_per_sec=script.chars_per_sec,
        segments=segments,
    )
    return updated, missing


def voice_reflow(
    project: ProjectPaths,
    script: Script,
    edl: Edl,
    analysis: Analysis,
    cfg: Config,
) -> VoiceReflowResult:
    """按真实配音时长重排画面。

    只伸缩每段已有的 cut，不换镜头——用户在审稿阶段认可的画面选择要保住。
    某段伸缩得太狠（超过 cfg.voice.max_stretch 倍）或夹回可用区间后仍然对不上，
    会出现在 strained 里，由调用方提示用户重排那一段。

    参数：
        project:  项目路径
        script:   口播稿
        edl:      现有剪辑决策表
        analysis: 镜头清单
        cfg:      全部配置
    返回：VoiceReflowResult
    抛出：VoiceError
    """
    clips = voice_scan(project, cfg)
    updated, missing = voice_apply_durations(script, clips)

    warnings: list[str] = []
    if missing:
        warnings.append(
            f"第 {'、'.join(map(str, missing))} 段没有配音文件，这些段仍按估算时长排"
        )
    extra = sorted({c.seg_id for c in clips} - {s.seg_id for s in updated.segments})
    if extra:
        warnings.append(
            f"voice/ 里有第 {'、'.join(map(str, extra))} 段的音频，但稿子里没有这些段，已忽略"
        )

    # 伸缩幅度太大说明稿子和画面本来就对不上，提前说出来
    strained: list[int] = []
    for seg in edl.segments:
        target = updated.segment_by_id(seg.seg_id)
        if target is None or seg.seg_id in missing:
            continue
        old = seg.duration()
        if old > 0:
            ratio = target.est_duration / old
            if ratio > cfg.voice.max_stretch or ratio < 1.0 / cfg.voice.max_stretch:
                strained.append(seg.seg_id)

    reflowed, touched = plan_autofix(edl, updated, analysis, cfg.plan)
    # 等比伸缩会被 usable 卡住，再用两级兜底把画面补到盖住配音
    reflowed, short = voice_cover_audio(reflowed, updated, analysis, cfg)

    strained = sorted(set(strained) | set(short))
    if short:
        warnings.append(
            f"第 {'、'.join(map(str, short))} 段的画面补不到配音长度，素材就这么多；"
            f"这几段会出现有声无画，把台词说短一点或者补拍"
        )
    elif strained:
        warnings.append(
            f"第 {'、'.join(map(str, strained))} 段伸缩幅度较大，建议看一眼成片"
        )
    if touched:
        warnings.append(f"按配音时长重排了第 {'、'.join(map(str, touched))} 段的画面")

    return VoiceReflowResult(
        clips=clips,
        script=updated,
        edl=reflowed,
        missing=missing,
        strained=strained,
        warnings=warnings,
    )


def _extend_cut(cut: Cut, shot: Shot, extra: float, cfg: Config) -> tuple[Cut, float]:
    """把一个 cut 往外放宽，吃掉 usable 之外、镜头之内的部分。

    `usable` 是保守裁剪，掐掉了开头的晃动和结尾的收镜。配音撑不住时，
    用这些稍差的画面也好过有声无画。先往后延，不够再往前延。

    参数：
        cut:   要放宽的 cut
        shot:  它所属的镜头
        extra: 还差多少秒
        cfg:   全部配置
    返回：(放宽后的 Cut, 仍然差的秒数)
    """
    room_after = max(shot.end - cut.out_, 0.0)
    take_after = min(extra, room_after, cfg.plan.max_cut - cut.duration)
    new_out = cut.out_ + max(take_after, 0.0)
    extra -= max(take_after, 0.0)

    new_in = cut.in_
    if extra > 0.01:
        room_before = max(cut.in_ - shot.start, 0.0)
        take_before = min(extra, room_before, cfg.plan.max_cut - (new_out - new_in))
        new_in -= max(take_before, 0.0)
        extra -= max(take_before, 0.0)

    widened = Cut.model_validate(
        {"shot_id": cut.shot_id, "in": round(new_in, 3), "out": round(new_out, 3)}
    )
    return widened, max(extra, 0.0)


def _fill_from_spare_shot(
    needed: float,
    analysis: Analysis,
    used: set[str],
    cfg: Config,
    allow_reuse: bool = False,
) -> Cut | None:
    """挑一个镜头切出一段补足缺口。

    优先用还没用过的镜头；`allow_reuse` 为真时退而求其次，允许复用已经用过的。
    复用确实不理想，但比成片末尾有声无画强——`reuse_shots` 是偏好，不是硬约束。
    两种情况下都挑可用时长够、画质最好的那个。

    参数：
        needed:      还差多少秒
        analysis:    镜头清单
        used:        已经用掉的 shot_id
        cfg:         全部配置
        allow_reuse: 没有空闲镜头时是否允许复用
    返回：补充的 Cut；没有合适镜头时返回 None
    """
    from .script import script_usable_seconds_of

    want = min(max(needed, cfg.plan.min_cut), cfg.plan.max_cut)
    pool = [s for s in analysis.shots() if script_usable_seconds_of(s) >= want - 0.01]
    candidates = [s for s in pool if s.shot_id not in used]
    if not candidates and allow_reuse:
        candidates = pool
    if not candidates:
        return None

    pick = min(candidates, key=lambda s: s.blur + s.shake)
    for lo, hi in pick.usable_or_full():
        if hi - lo >= want - 0.01:
            return Cut.model_validate(
                {"shot_id": pick.shot_id, "in": round(lo, 3), "out": round(lo + want, 3)}
            )
    return None


def voice_cover_audio(
    edl: Edl,
    script: Script,
    analysis: Analysis,
    cfg: Config,
) -> tuple[Edl, list[int]]:
    """让每段画面至少盖住它那段配音，避免有声无画。

    三级兜底，一级比一级退让：
        1. 把已有的 cut 放宽到 usable 之外、镜头之内（吃掉保守掐掉的部分）
        2. 从还没用过的镜头里补一个 cut（一段最多 3 个）
        3. 还不够就复用已经用过的镜头——不理想，但比有声无画强

    都做完仍然不够的段落会被返回，由调用方报给用户。

    参数：
        edl:      按配音时长伸缩过的剪辑决策表
        script:   配音时长已写进 est_duration 的口播稿
        analysis: 镜头清单
        cfg:      全部配置
    返回：(补过的 Edl, 仍然盖不住的段号)
    """
    used = {c.shot_id for seg in edl.segments for c in seg.cuts}
    segments: list[EdlSegment] = []
    short: list[int] = []

    for seg in edl.segments:
        target = script.segment_by_id(seg.seg_id)
        gap = (target.est_duration - seg.duration()) if target else 0.0
        if gap <= cfg.plan.seg_tolerance:
            segments.append(seg)
            continue

        cuts = list(seg.cuts)
        # 一级：放宽已有的 cut，从最后一个往前
        for i in range(len(cuts) - 1, -1, -1):
            if gap <= 0.01:
                break
            shot = analysis.shot_by_id(cuts[i].shot_id)
            if shot is None:
                continue
            cuts[i], gap = _extend_cut(cuts[i], shot, gap, cfg)

        # 二级：从没用过的镜头补一个；三级：实在没有了就复用，总好过有声无画
        for allow_reuse in (False, True):
            while gap > cfg.plan.seg_tolerance and len(cuts) < 3:
                extra = _fill_from_spare_shot(gap, analysis, used, cfg, allow_reuse)
                if extra is None:
                    break
                cuts.append(extra)
                used.add(extra.shot_id)
                gap -= extra.duration
            if gap <= cfg.plan.seg_tolerance:
                break

        if gap > cfg.plan.seg_tolerance:
            short.append(seg.seg_id)

        segments.append(
            EdlSegment(
                seg_id=seg.seg_id,
                cuts=cuts,
                transition=seg.transition,
                reason=seg.reason,
            )
        )

    return (
        Edl(version=edl.version, target_duration=edl.target_duration, segments=segments),
        short,
    )


def voice_save(project: ProjectPaths, result: VoiceReflowResult) -> None:
    """把回填结果落盘（script.json 和 edl.json）。

    参数：
        project: 项目路径
        result:  voice_reflow 的结果
    返回：无
    """
    from .plan import plan_save

    script_save(result.script, project.script_json)
    plan_save(result.edl, project.edl_json)


def voice_track_paths(result: VoiceReflowResult, script: Script) -> list[Path] | None:
    """按段落顺序给出配音文件路径，供 render 拼成一条配音轨。

    只有每一段都有配音时才返回列表——缺段的话顺序拼接会错位，
    那种情况下宁可不加配音轨，让用户先补齐。

    参数：
        result: 回填结果
        script: 回填后的口播稿
    返回：按段号排序的路径列表；有缺段时返回 None
    """
    by_seg = {c.seg_id: c.path for c in result.clips}
    paths: list[Path] = []
    for seg in script.segments:
        path = by_seg.get(seg.seg_id)
        if path is None:
            return None
        paths.append(path)
    return paths
