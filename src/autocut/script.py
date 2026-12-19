"""script：口播稿的估时、落盘、Markdown 互转、字幕生成。

口播稿本身由 AI 写（Agent 模式下是 Claude Code），本模块负责：
    1. 按 chars_per_sec 估算每段朗读时长
    2. 组织交给 AI 的上下文（brief + 镜头清单）
    3. script.json ↔ script.md 互转，让用户能直接改文字
    4. 由口播稿和 EDL 生成 script.srt

依赖：config、models、paths。不依赖其他流水线模块。
"""

from __future__ import annotations

import re
from pathlib import Path

from .config import Config, ScriptConfig
from .models import (
    Analysis,
    Edl,
    Script,
    ScriptSegment,
    Shot,
    models_dump_json,
    models_load_json,
)
from .paths import ProjectPaths

# script.md 的段落标题：## [1] 00:00.0 – 00:05.5
_SEG_HEADER_RE = re.compile(r"^##\s*\[(\d+)\]")

# 画面说明行，回填时跳过
_VISUAL_LINE_RE = re.compile(r"^>\s*画面：")

# 拉丁字母/数字词：估时按「一个词约等于两个汉字」折算
_LATIN_WORD_RE = re.compile(r"[A-Za-z]+|\d+(?:[.,]\d+)?")

# 中文标点在朗读时有停顿，按半个字计
_PAUSE_CHARS = "，。、；：？！…—《》（）“”‘’"


class ScriptError(RuntimeError):
    """script 阶段的可读错误。"""


def script_estimate_duration(text: str, chars_per_sec: float) -> float:
    """估算一段中文口播的朗读时长。

    汉字按 1 个计，拉丁词和数字按 2 个汉字计（念出来更慢），
    中文标点按 0.5 个计（停顿）。

    参数：
        text:          口播文字
        chars_per_sec: 每秒几个汉字
    返回：秒数，保留一位小数，最少 0.5 秒

    >>> script_estimate_duration("今天我又来了。", 4.0)
    1.6
    """
    if chars_per_sec <= 0:
        raise ScriptError("chars_per_sec 必须大于 0")

    latin_words = _LATIN_WORD_RE.findall(text)
    stripped = _LATIN_WORD_RE.sub("", text)

    han = sum(1 for ch in stripped if not ch.isspace() and ch not in _PAUSE_CHARS)
    pauses = sum(1 for ch in stripped if ch in _PAUSE_CHARS)

    weight = han + pauses * 0.5 + len(latin_words) * 2
    return max(round(weight / chars_per_sec, 1), 0.5)


def script_read_brief(project: ProjectPaths) -> str:
    """读 brief.txt 的原文，交给 AI 当上下文。

    autocut new 写出来的是个只有字段名的空模板，那种情况视为用户没写，
    返回空串，免得模型照着「主题：」这种空壳瞎编。
    需要结构化字段（风格、目标时长）的地方用 brief.brief_read()。

    参数：
        project: 项目路径
    返回：brief 原文，或空串
    """
    from .brief import brief_read

    brief = brief_read(project.brief)
    return "" if brief.is_empty() else brief.raw


def script_context(
    project: ProjectPaths,
    analysis: Analysis,
    cfg: Config,
) -> dict:
    """组织交给 AI 写稿的上下文。

    除了 brief 和镜头清单，还必须把**素材预算**交代清楚：
    可用画面总秒数、镜头数、单镜头时长上下限。少了这几项，模型会按目标时长
    写出素材根本撑不起来的稿子（实测写过 54.6s 的稿配 26.1s 的素材），
    后面排片必然崩，而且崩得很难看——模型会拿一个镜头反复切碎去填。

    参数：
        project:  项目路径
        analysis: 镜头清单
        cfg:      全部配置
    返回：可直接序列化进 prompt 的 dict
    """
    shots = [
        {
            "shot_id": s.shot_id,
            "summary": s.summary,
            "tags": s.tags,
            "role": [r.value for r in s.role],
            "usable": round(script_usable_seconds_of(s), 2),
            "blur": s.blur,
            "shake": s.shake,
        }
        for s in analysis.shots()
    ]
    budget = script_footage_budget(analysis, cfg)
    return {
        "brief": script_read_brief(project),
        "project_name": project.root.name,
        "target_duration": cfg.script.target_duration,
        "max_duration": cfg.script.max_duration,
        "chars_per_sec": cfg.script.chars_per_sec,
        "style": cfg.script.style,
        "opening_template": cfg.script.opening_template,
        "footage_budget": budget,
        "shots": shots,
    }


def script_usable_seconds_of(shot: Shot) -> float:
    """一个镜头所有可用区间的总长。"""
    return sum(hi - lo for lo, hi in shot.usable_or_full())


def script_footage_budget(analysis: Analysis, cfg: Config) -> dict:
    """算出素材能撑起多长的稿子，连同约束一起交给 AI。

    `max_script_seconds` 是硬上限：不允许重复用镜头时，全片朗读时长不可能
    超过可用画面总长。`suggested_segments` 给个段数参考，免得模型拆得太碎
    导致每段短于单镜头下限。

    参数：
        analysis: 镜头清单
        cfg:      全部配置
    返回：可序列化进 prompt 的 dict
    """
    shots = analysis.shots()
    usable_total = sum(script_usable_seconds_of(s) for s in shots)
    # 允许复用时上限放开，但仍以目标时长为准
    ceiling = (
        float(cfg.script.max_duration)
        if cfg.plan.reuse_shots
        else round(usable_total, 1)
    )
    effective = min(float(cfg.script.target_duration), ceiling)
    # 每段至少要够一个最短镜头，否则排片无解
    max_segments = max(1, int(effective // cfg.plan.min_cut))

    return {
        "usable_seconds_total": round(usable_total, 1),
        "shot_count": len(shots),
        "reuse_shots_allowed": cfg.plan.reuse_shots,
        "max_script_seconds": round(effective, 1),
        "max_segments": max_segments,
        "min_cut": cfg.plan.min_cut,
        "max_cut": cfg.plan.max_cut,
    }


def script_normalize(script: Script, cfg: ScriptConfig) -> Script:
    """按配置重算每段的估时，并把段号整理成从 1 连续递增。

    AI 给的 est_duration 不一定和文字对得上，一律以本地估算为准，
    这样 plan 的时长校验才有意义。

    参数：
        script: AI 写的或用户改过的口播稿
        cfg:    script 配置
    返回：新的 Script
    """
    cps = script.chars_per_sec or cfg.chars_per_sec
    segments = [
        ScriptSegment(
            seg_id=i,
            text=seg.text.strip(),
            est_duration=script_estimate_duration(seg.text, cps),
            visual_hint=seg.visual_hint,
            shot_id=seg.shot_id,
        )
        for i, seg in enumerate(script.segments, start=1)
        if seg.text.strip()
    ]
    if not segments:
        raise ScriptError("口播稿一段文字都没有")

    return Script(
        title=script.title,
        style=script.style,
        chars_per_sec=cps,
        segments=segments,
    )


def script_check_duration(script: Script, cfg: ScriptConfig) -> list[str]:
    """检查全片时长是否超限，返回可读的警告列表（空列表表示没问题）。"""
    warnings: list[str] = []
    total = script.total_duration()
    if total > cfg.max_duration:
        warnings.append(
            f"全片预计 {total:.1f}s，超过上限 {cfg.max_duration}s，需要删减文字"
        )
    elif total > cfg.target_duration * 1.3:
        warnings.append(
            f"全片预计 {total:.1f}s，明显超过目标 {cfg.target_duration}s，建议删减"
        )
    return warnings


def script_draft(project: ProjectPaths, analysis: Analysis, cfg: Config) -> Script:
    """不调用 AI，用镜头描述拼一份口播稿草稿。

    每个镜头一段，文字就是镜头描述。它只用于自测和 AI 失败时的降级路径，
    正式出片应该由 AI 写。

    参数：
        project:  项目路径
        analysis: 镜头清单
        cfg:      全部配置
    返回：Script
    """
    cps = cfg.script.chars_per_sec
    segments: list[ScriptSegment] = []
    for i, shot in enumerate(analysis.shots(), start=1):
        text = shot.summary or f"第 {i} 个画面"
        segments.append(
            ScriptSegment(
                seg_id=i,
                text=text,
                est_duration=script_estimate_duration(text, cps),
                visual_hint=shot.summary,
                # 草稿本来就是一个镜头一段，天然对得上
                shot_id=shot.shot_id,
            )
        )

    return Script(
        title=project.root.name,
        style=cfg.script.style,
        chars_per_sec=cps,
        segments=segments,
    )


# --------------------------------------------------------------------------
# 时间码与 Markdown / SRT
# --------------------------------------------------------------------------


def script_timeline(script: Script, edl: Edl | None = None) -> list[tuple[float, float]]:
    """算出每段在成片里的起止时间。

    有 EDL 时用画面实际时长（成片里就是这个长度），没有时用估时。

    参数：
        script: 口播稿
        edl:    剪辑决策表，可为 None
    返回：[(start, end), ...]，顺序与 script.segments 一致
    """
    spans: list[tuple[float, float]] = []
    cursor = 0.0
    for seg in script.segments:
        if edl is not None:
            edl_seg = edl.segment_by_id(seg.seg_id)
            length = edl_seg.duration() if edl_seg else seg.est_duration
        else:
            length = seg.est_duration
        spans.append((round(cursor, 3), round(cursor + length, 3)))
        cursor += length
    return spans


def script_format_timecode(seconds: float) -> str:
    """把秒格式化成 mm:ss.s，给人看的时间码。

    参数：
        seconds: 秒数
    返回：形如 "01:23.4" 的字符串

    >>> script_format_timecode(83.42)
    '01:23.4'
    """
    minutes = int(seconds // 60)
    rest = seconds - minutes * 60
    return f"{minutes:02d}:{rest:04.1f}"


def _fmt_srt(seconds: float) -> str:
    """把秒格式化成 SRT 的 hh:mm:ss,mmm。"""
    total_ms = int(round(seconds * 1000))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    return f"{total_s // 3600:02d}:{(total_s % 3600) // 60:02d}:{total_s % 60:02d},{ms:03d}"


def script_to_markdown(
    script: Script,
    analysis: Analysis | None = None,
    edl: Edl | None = None,
) -> str:
    """生成 script.md：带时间码的口播稿，用户可以直接改文字。

    参数：
        script:   口播稿
        analysis: 镜头清单，用来把 shot_id 换成人能看懂的描述
        edl:      剪辑决策表，用来算真实时间码和画面说明
    返回：Markdown 文本
    """
    spans = script_timeline(script, edl)
    lines: list[str] = [f"# {script.title}", ""]
    lines += [
        "改这个文件里的文字即可；段号 `[n]` 不要改动，render 会按它回填 script.json。",
        "",
    ]

    for seg, (start, end) in zip(script.segments, spans, strict=True):
        lines.append(f"## [{seg.seg_id}] {script_format_timecode(start)} – {script_format_timecode(end)}")
        lines.append(seg.text)

        visual = _visual_line(seg.seg_id, analysis, edl) or seg.visual_hint
        if visual:
            lines.append(f"> 画面：{visual}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _visual_line(seg_id: int, analysis: Analysis | None, edl: Edl | None) -> str:
    """拼出某一段的画面说明：用镜头描述连成 "A → B"。"""
    if edl is None:
        return ""
    edl_seg = edl.segment_by_id(seg_id)
    if edl_seg is None:
        return ""

    names: list[str] = []
    for cut in edl_seg.cuts:
        label = cut.shot_id
        if analysis is not None:
            shot = analysis.shot_by_id(cut.shot_id)
            clip = analysis.clip_of_shot(cut.shot_id)
            if shot is not None and shot.summary:
                label = shot.summary
            elif clip is not None:
                label = clip.description
        names.append(label)
    return " → ".join(names)


def script_parse_markdown(text: str) -> dict[int, str]:
    """从 script.md 里解析出「段号 → 文字」。

    参数：
        text: script.md 全文
    返回：{段号: 文字}
    抛出：ScriptError（一个段落标题都没找到）
    """
    result: dict[int, list[str]] = {}
    current: int | None = None

    for raw in text.splitlines():
        line = raw.rstrip()
        header = _SEG_HEADER_RE.match(line)
        if header:
            current = int(header.group(1))
            result[current] = []
            continue
        if current is None:
            continue
        if _VISUAL_LINE_RE.match(line) or line.startswith("#"):
            continue
        if line.strip():
            result[current].append(line.strip())

    if not result:
        raise ScriptError("script.md 里找不到 `## [段号]` 形式的段落标题，无法回填")

    return {seg_id: " ".join(parts).strip() for seg_id, parts in result.items() if parts}


def script_apply_markdown(script: Script, md_text: str, cfg: ScriptConfig) -> tuple[Script, list[int]]:
    """把用户改过的 script.md 回填进 Script，并重算估时。

    参数：
        script:  原口播稿
        md_text: 用户编辑后的 script.md
        cfg:     script 配置
    返回：(新的 Script, 文字有改动的段号列表)
    抛出：ScriptError
    """
    edits = script_parse_markdown(md_text)
    changed: list[int] = []

    segments: list[ScriptSegment] = []
    for seg in script.segments:
        new_text = edits.get(seg.seg_id, seg.text).strip()
        if new_text != seg.text.strip():
            changed.append(seg.seg_id)
        segments.append(
            ScriptSegment(
                seg_id=seg.seg_id,
                text=new_text,
                est_duration=script_estimate_duration(new_text, script.chars_per_sec),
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
    return script_normalize(updated, cfg), changed


def _fmt_ass(seconds: float) -> str:
    """把秒格式化成 ASS 的 h:mm:ss.cc（百分秒）。"""
    total_cs = int(round(seconds * 100))
    cs = total_cs % 100
    total_s = total_cs // 100
    return f"{total_s // 3600:d}:{(total_s % 3600) // 60:02d}:{total_s % 60:02d}.{cs:02d}"


def _escape_ass_text(text: str) -> str:
    """转义 ASS 正文里的特殊字符：大括号是样式覆盖标记，换行要写成 \\N。"""
    return (
        text.replace("\\", "\\\\")
        .replace("{", "\\{")
        .replace("}", "\\}")
        .replace("\n", "\\N")
    )


def script_to_ass(
    script: Script,
    edl: Edl | None,
    font: str,
    font_size: int,
    margin_v: int,
    play_res_x: int,
    play_res_y: int,
) -> str:
    """生成带样式的 ASS 字幕，供烧进画面用。

    样式写进文件本身，而不是用 FFmpeg 的 force_style：force_style 的值里有逗号，
    在新版 filtergraph 解析器上会被当成滤镜分隔符而解析失败，
    写进 ASS 以后滤镜参数里就只剩一个路径了。

    参数：
        script:      口播稿
        edl:         剪辑决策表，用来算真实时间码
        font:        字体名
        font_size:   字号（相对 play_res_y 的分辨率）
        margin_v:    距画面底部的像素，用来避开 TikTok 底部按钮区
        play_res_x:  样式参照的画面宽
        play_res_y:  样式参照的画面高
    返回：ASS 文本
    """
    spans = script_timeline(script, edl)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {play_res_x}
PlayResY: {play_res_y}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{font_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,40,40,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [
        f"Dialogue: 0,{_fmt_ass(start)},{_fmt_ass(end)},Default,,0,0,0,,{_escape_ass_text(seg.text)}"
        for seg, (start, end) in zip(script.segments, spans, strict=True)
    ]
    return header + "\n".join(lines) + "\n"


def script_to_srt(script: Script, edl: Edl | None = None) -> str:
    """生成 SRT 字幕。

    参数：
        script: 口播稿
        edl:    剪辑决策表；给了就按画面实际时长排时间码
    返回：SRT 文本
    """
    spans = script_timeline(script, edl)
    blocks: list[str] = []
    for i, (seg, (start, end)) in enumerate(zip(script.segments, spans, strict=True), start=1):
        blocks.append(
            f"{i}\n{_fmt_srt(start)} --> {_fmt_srt(end)}\n{seg.text}\n"
        )
    return "\n".join(blocks)


# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------


def script_save(script: Script, path: Path) -> None:
    """把口播稿写成 JSON。"""
    models_dump_json(script, path)


def script_load(project: ProjectPaths) -> Script:
    """读取 work/script.json。

    抛出：ScriptError（文件不存在，提示先跑哪一步）
    """
    if not project.script_json.is_file():
        raise ScriptError(
            f"还没有 {project.script_json.name}。Agent 模式请按 prompts/write_script.md 写，"
            f"API 模式请运行：autocut script {project.root.name}"
        )
    return models_load_json(Script, project.script_json)
