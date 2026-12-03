"""script 的估时、Markdown 互转、字幕生成。"""

from __future__ import annotations

import pytest

from autocut.config import ScriptConfig
from autocut.models import Cut, Edl, EdlSegment, Script, ScriptSegment
from autocut.script import (
    ScriptError,
    script_apply_markdown,
    script_estimate_duration,
    script_normalize,
    script_parse_markdown,
    script_timeline,
    script_to_markdown,
    script_to_srt,
)


def _script() -> Script:
    return Script(
        title="德国留子超市比价 vlog",
        style="自嘲",
        chars_per_sec=4.0,
        segments=[
            ScriptSegment(seg_id=1, text="今天我又来 Lidl 了。", est_duration=3.0, visual_hint="门口"),
            ScriptSegment(seg_id=2, text="就为了省那 30 分。", est_duration=2.5, visual_hint="价格牌"),
        ],
    )


def _edl() -> Edl:
    return Edl(
        target_duration=60,
        segments=[
            EdlSegment(
                seg_id=1,
                cuts=[Cut.model_validate({"shot_id": "c01_s1", "in": 0.0, "out": 3.2})],
            ),
            EdlSegment(
                seg_id=2,
                cuts=[Cut.model_validate({"shot_id": "c02_s1", "in": 1.0, "out": 3.5})],
            ),
        ],
    )


def test_estimate_counts_han_characters() -> None:
    assert script_estimate_duration("今天我又来了", 4.0) == pytest.approx(1.5)


def test_estimate_counts_latin_as_two_han() -> None:
    # "Lidl" 念出来比一个汉字慢，按两个汉字折算
    plain = script_estimate_duration("今天我又来了", 4.0)
    with_latin = script_estimate_duration("今天我又来 Lidl 了", 4.0)
    assert with_latin > plain


def test_estimate_has_floor() -> None:
    assert script_estimate_duration("啊", 4.0) == 0.5


def test_estimate_rejects_bad_speed() -> None:
    with pytest.raises(ScriptError):
        script_estimate_duration("文字", 0)


def test_normalize_recomputes_durations_and_renumbers() -> None:
    raw = Script(
        title="t",
        segments=[
            ScriptSegment(seg_id=1, text="第一段文字在这里", est_duration=99.0),
            ScriptSegment(seg_id=2, text="第二段", est_duration=0.1),
        ],
    )
    out = script_normalize(raw, ScriptConfig())
    assert [s.seg_id for s in out.segments] == [1, 2]
    assert out.segments[0].est_duration == pytest.approx(2.0)


def test_timeline_uses_edl_durations() -> None:
    spans = script_timeline(_script(), _edl())
    assert spans[0] == (0.0, 3.2)
    assert spans[1] == (3.2, 5.7)


def test_markdown_roundtrip() -> None:
    script = _script()
    md = script_to_markdown(script, None, _edl())
    assert "## [1] 00:00.0 – 00:03.2" in md

    parsed = script_parse_markdown(md)
    assert parsed[1] == "今天我又来 Lidl 了。"
    assert parsed[2] == "就为了省那 30 分。"


def test_markdown_edit_is_applied_and_retimed() -> None:
    script = _script()
    md = script_to_markdown(script, None, _edl()).replace(
        "就为了省那 30 分。", "就为了省那 30 分，结果油钱花了 2 欧。"
    )
    updated, changed = script_apply_markdown(script, md, ScriptConfig())

    assert changed == [2]
    assert "油钱" in updated.segments[1].text
    # 文字变长了，估时必须跟着变长
    assert updated.segments[1].est_duration > script.segments[1].est_duration


def test_markdown_without_headers_is_rejected() -> None:
    with pytest.raises(ScriptError, match="找不到"):
        script_parse_markdown("这里没有段落标题")


def test_visual_hint_line_is_not_parsed_as_text() -> None:
    md = "## [1] 00:00.0 – 00:03.0\n正文\n> 画面：门口 → 货架\n"
    assert script_parse_markdown(md) == {1: "正文"}


def test_srt_format() -> None:
    srt = script_to_srt(_script(), _edl())
    assert "00:00:00,000 --> 00:00:03,200" in srt
    assert "00:00:03,200 --> 00:00:05,700" in srt
    assert srt.startswith("1\n")


# --------------------------------------------------------------------------
# ASS 字幕（烧进画面用）
# --------------------------------------------------------------------------


def _ass() -> str:
    from autocut.script import script_to_ass

    return script_to_ass(
        _script(), _edl(), font="PingFang SC", font_size=64,
        margin_v=220, play_res_x=1080, play_res_y=1920,
    )


def test_ass_has_style_and_resolution() -> None:
    ass = _ass()
    assert "PlayResX: 1080" in ass
    assert "PlayResY: 1920" in ass
    # 样式必须写在文件里，而不是靠 force_style 传给滤镜
    assert "Style: Default,PingFang SC,64," in ass
    assert ass.rstrip().endswith("就为了省那 30 分。")


def test_ass_timecodes_follow_the_edl() -> None:
    ass = _ass()
    assert "Dialogue: 0,0:00:00.00,0:00:03.20," in ass
    assert "Dialogue: 0,0:00:03.20,0:00:05.70," in ass


def test_ass_escapes_braces_and_newlines() -> None:
    from autocut.models import Script, ScriptSegment
    from autocut.script import script_to_ass

    script = Script(
        title="t",
        segments=[ScriptSegment(seg_id=1, text="前{样式}后\n换行", est_duration=2.0)],
    )
    ass = script_to_ass(script, None, "PingFang SC", 64, 220, 1080, 1920)
    body = ass.splitlines()[-1]
    # 大括号是 ASS 的样式覆盖标记，换行必须写成 \N，否则这一行会被截断
    assert r"\{样式\}" in body
    assert r"\N" in body
    assert "\n换行" not in body


def test_ass_bottom_margin_avoids_ui_overlay() -> None:
    ass = _ass()
    style = next(line for line in ass.splitlines() if line.startswith("Style: Default"))
    # Alignment=2（底部居中），MarginV 是倒数第二个字段
    fields = style.split(",")
    assert fields[18] == "2"
    assert fields[21] == "220"
