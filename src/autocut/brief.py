"""brief：解析项目里的 brief.txt。

brief.txt 是用户手写的自由文本，但其中几项是有约束力的设定，程序必须认：

    主题：慕尼黑圣诞市场喝热红酒
    想讲的点：热红酒 5 欧一杯，杯子还要再交 5 欧押金
    风格：自嘲
    目标时长：30 秒

「风格」决定加载哪个 prompts/styles/*.md，「目标时长」决定稿子写多长。
不解析的话这两行就是摆设——用户写了没反应，是比不支持更糟的体验。
其余内容原样作为上下文交给 AI。

依赖：config（取默认值和合法取值）。不依赖任何流水线模块。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path

from .config import Config

# 字段名 → 规范化的键。全半角冒号都认，字段名两侧允许空格
_FIELD_ALIASES: dict[str, str] = {
    "主题": "topic",
    "题目": "topic",
    "想讲的点": "points",
    "要讲的点": "points",
    "内容": "points",
    "风格": "style",
    "目标时长": "target_duration",
    "时长": "target_duration",
    "结构": "structure",
}

_FIELD_RE = re.compile(
    r"^\s*(" + "|".join(map(re.escape, _FIELD_ALIASES)) + r")\s*[:：]\s*(.*)$"
)

# 从「30 秒」「约 45s」「1 分钟」里抠出秒数
_SECONDS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(分钟|分|秒|s|sec)?", re.IGNORECASE)


@dataclass(frozen=True)
class Brief:
    """brief.txt 解析后的结果。字段缺失时为 None。"""

    topic: str | None = None
    points: str | None = None
    style: str | None = None
    target_duration: int | None = None
    structure: str | None = None
    raw: str = ""

    def is_empty(self) -> bool:
        """除 raw 外没有任何有效字段时为 True。"""
        return not any((self.topic, self.points, self.style, self.target_duration, self.structure))


def _parse_seconds(text: str) -> int | None:
    """从自由文本里解析出秒数，解析不了返回 None。

    参数：
        text: 形如 "30 秒"、"约 45s"、"1 分钟"
    返回：秒数（整数）或 None

    >>> _parse_seconds("30 秒")
    30
    >>> _parse_seconds("1 分钟")
    60
    """
    match = _SECONDS_RE.search(text)
    if not match:
        return None
    value = float(match.group(1))
    unit = (match.group(2) or "").lower()
    if unit in ("分钟", "分"):
        value *= 60
    return int(round(value))


def brief_parse(text: str) -> Brief:
    """解析 brief.txt 的内容。

    认的是「字段名：值」这种行；一个字段的值可以跨多行，直到下一个字段名出现。
    不认识的行归进 raw，仍然会作为上下文交给 AI，不丢信息。

    参数：
        text: brief.txt 全文
    返回：Brief
    """
    fields: dict[str, list[str]] = {}
    current: str | None = None

    for line in text.splitlines():
        match = _FIELD_RE.match(line)
        if match:
            current = _FIELD_ALIASES[match.group(1)]
            fields.setdefault(current, [])
            value = match.group(2).strip()
            if value:
                fields[current].append(value)
            continue
        if current is not None and line.strip():
            # 续行：归到上一个字段
            fields[current].append(line.strip())

    def joined(key: str) -> str | None:
        parts = [p for p in fields.get(key, []) if p]
        return " ".join(parts) if parts else None

    duration_text = joined("target_duration")
    return Brief(
        topic=joined("topic"),
        points=joined("points"),
        style=joined("style"),
        target_duration=_parse_seconds(duration_text) if duration_text else None,
        structure=joined("structure"),
        raw=text.strip(),
    )


def brief_read(path: Path) -> Brief:
    """读取并解析 brief.txt，文件不存在时返回空 Brief。

    参数：
        path: brief.txt 路径
    返回：Brief
    """
    if not path.is_file():
        return Brief()
    return brief_parse(path.read_text(encoding="utf-8"))


def brief_apply(cfg: Config, brief: Brief, available_styles: list[str]) -> tuple[Config, list[str]]:
    """把 brief 里的设定盖到配置上。

    只盖「风格」和「目标时长」两项——这两项有程序行为，别的都是给 AI 看的文本。
    命令行参数优先级更高，所以调用方应当先 apply brief 再 apply 命令行覆盖。

    参数：
        cfg:              当前配置
        brief:            解析后的 brief
        available_styles: prompts/styles/ 下已有的风格名
    返回：(新配置, 给用户看的提示列表)
    """
    notes: list[str] = []
    script_cfg = cfg.script

    if brief.style:
        if brief.style in available_styles:
            script_cfg = replace(script_cfg, style=brief.style)
            notes.append(f"按 brief 用风格「{brief.style}」")
        else:
            notes.append(
                f'brief 里的风格「{brief.style}」没有对应的 prompts/styles/{brief.style}.md，'
                f"改用「{script_cfg.style}」；已有风格：{'、'.join(available_styles)}"
            )

    if brief.target_duration:
        if brief.target_duration > cfg.script.max_duration:
            notes.append(
                f"brief 里的目标时长 {brief.target_duration}s 超过上限 "
                f"{cfg.script.max_duration}s，按上限处理"
            )
            script_cfg = replace(script_cfg, target_duration=cfg.script.max_duration)
        else:
            script_cfg = replace(script_cfg, target_duration=brief.target_duration)
            notes.append(f"按 brief 用目标时长 {brief.target_duration}s")

    return replace(cfg, script=script_cfg), notes
