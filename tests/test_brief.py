"""brief.txt 的解析与生效。"""

from __future__ import annotations

from pathlib import Path

import pytest

from autocut.brief import Brief, brief_apply, brief_parse, brief_read
from autocut.config import Config, config_load

STYLES = ["default", "自嘲", "逻辑喜剧"]


def test_parses_all_fields() -> None:
    b = brief_parse(
        "主题：慕尼黑圣诞市场喝热红酒\n"
        "想讲的点：热红酒 5 欧一杯，杯子还要再交 5 欧押金\n"
        "风格：自嘲\n"
        "目标时长：30 秒\n"
    )
    assert b.topic == "慕尼黑圣诞市场喝热红酒"
    assert "5 欧押金" in b.points
    assert b.style == "自嘲"
    assert b.target_duration == 30


def test_half_width_colon_is_accepted() -> None:
    assert brief_parse("风格: 自嘲").style == "自嘲"


def test_value_can_span_multiple_lines() -> None:
    b = brief_parse("想讲的点：第一点\n第二点\n第三点\n风格：自嘲")
    assert b.points == "第一点 第二点 第三点"
    # 续行不该把后面的字段吃掉
    assert b.style == "自嘲"


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("30 秒", 30), ("45s", 45), ("1 分钟", 60), ("1.5 分钟", 90), ("约 20 秒", 20)],
)
def test_duration_units(text: str, seconds: int) -> None:
    assert brief_parse(f"目标时长：{text}").target_duration == seconds


def test_unparseable_duration_is_none() -> None:
    assert brief_parse("目标时长：短一点").target_duration is None


def test_empty_template_is_empty() -> None:
    # autocut new 写出来的空模板不该被当成用户填过
    assert brief_parse("主题：\n想讲的点：\n风格：\n目标时长：\n").is_empty()


def test_unknown_lines_are_kept_in_raw() -> None:
    b = brief_parse("主题：圣诞市场\n随便写的一句话")
    assert "随便写的一句话" in b.raw


def test_missing_file_gives_empty_brief(tmp_path: Path) -> None:
    assert brief_read(tmp_path / "nope.txt").is_empty()


def test_apply_sets_style_and_duration(cfg: Config) -> None:
    out, notes = brief_apply(cfg, Brief(style="自嘲", target_duration=30), STYLES)
    assert out.script.style == "自嘲"
    assert out.script.target_duration == 30
    assert len(notes) == 2


def test_apply_rejects_unknown_style(cfg: Config) -> None:
    out, notes = brief_apply(cfg, Brief(style="赛博朋克"), STYLES)
    # 没有对应的 styles/*.md 就不能用，但要说清楚有哪些可选
    assert out.script.style == cfg.script.style
    assert any("赛博朋克" in n and "自嘲" in n for n in notes)


def test_apply_clamps_duration_to_max(cfg: Config) -> None:
    out, notes = brief_apply(cfg, Brief(target_duration=9999), STYLES)
    assert out.script.target_duration == cfg.script.max_duration
    assert any("上限" in n for n in notes)


def test_apply_without_fields_changes_nothing(cfg: Config) -> None:
    out, notes = brief_apply(cfg, Brief(), STYLES)
    assert out.script.style == cfg.script.style
    assert out.script.target_duration == cfg.script.target_duration
    assert notes == []


def test_real_project_brief_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "brief.txt"
    path.write_text("主题：圣诞市场\n风格：逻辑喜剧\n目标时长：1 分钟\n", encoding="utf-8")
    out, _ = brief_apply(config_load(), brief_read(path), STYLES)
    assert out.script.style == "逻辑喜剧"
    assert out.script.target_duration == 60
