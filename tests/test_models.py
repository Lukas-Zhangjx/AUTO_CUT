"""models 的校验规则。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from autocut.models import (
    Analysis,
    AnalyzedClip,
    Cut,
    Edl,
    EdlSegment,
    Script,
    ScriptSegment,
    Shot,
    models_schema,
)


def _shot(**kw) -> Shot:
    base = dict(shot_id="c01_s1", start=0.0, end=8.0, usable=[(0.5, 7.5)])
    base.update(kw)
    return Shot(**base)


def test_shot_rejects_reversed_range() -> None:
    with pytest.raises(ValidationError, match="必须大于"):
        _shot(start=5.0, end=1.0)


def test_shot_rejects_usable_outside_range() -> None:
    with pytest.raises(ValidationError, match="超出镜头范围"):
        _shot(usable=[(0.5, 9.0)])


def test_shot_usable_tolerates_one_frame_rounding() -> None:
    # AI 常把 end 四舍五入到 8.02，不该因此被判越界
    assert _shot(usable=[(0.0, 8.02)]).usable == [(0.0, 8.02)]


def test_shot_contains_and_usable_fallback() -> None:
    shot = _shot(usable=[])
    assert shot.usable_or_full() == [(0.0, 8.0)]
    assert shot.contains(1.0, 2.0)

    narrow = _shot(usable=[(2.0, 4.0)])
    assert narrow.contains(2.5, 3.5)
    assert not narrow.contains(1.0, 3.0)


def test_cut_uses_in_out_aliases() -> None:
    cut = Cut.model_validate({"shot_id": "c01_s1", "in": 1.0, "out": 3.5})
    assert cut.in_ == 1.0
    assert cut.duration == 2.5
    # 写回 JSON 时必须还是 in / out
    assert '"in"' in cut.model_dump_json(by_alias=True)


def test_cut_rejects_reversed() -> None:
    with pytest.raises(ValidationError, match="必须大于"):
        Cut.model_validate({"shot_id": "c01_s1", "in": 3.0, "out": 1.0})


def test_script_requires_continuous_seg_ids() -> None:
    with pytest.raises(ValidationError, match="连续递增"):
        Script(
            title="t",
            segments=[
                ScriptSegment(seg_id=1, text="a", est_duration=1.0),
                ScriptSegment(seg_id=3, text="b", est_duration=1.0),
            ],
        )


def test_extra_fields_are_rejected() -> None:
    # AI 写错字段名时要报错，而不是静默丢掉
    with pytest.raises(ValidationError):
        ScriptSegment.model_validate(
            {"seg_id": 1, "text": "a", "est_duration": 1.0, "duration": 2.0}
        )


def test_analysis_lookup_helpers() -> None:
    analysis = Analysis(
        clips=[
            AnalyzedClip(
                clip_id="c01",
                file="a.mp4",
                description="门口",
                duration=8.0,
                shots=[_shot()],
            )
        ]
    )
    assert analysis.shot_by_id("c01_s1") is not None
    assert analysis.shot_by_id("nope") is None
    assert analysis.clip_of_shot("c01_s1").clip_id == "c01"


def test_edl_duration_sums_cuts() -> None:
    edl = Edl(
        target_duration=60,
        segments=[
            EdlSegment(
                seg_id=1,
                cuts=[
                    Cut.model_validate({"shot_id": "a", "in": 0.0, "out": 2.0}),
                    Cut.model_validate({"shot_id": "b", "in": 1.0, "out": 2.5}),
                ],
            )
        ],
    )
    assert edl.duration() == pytest.approx(3.5)


@pytest.mark.parametrize("name", ["analysis", "script", "edl", "task", "ingest"])
def test_schema_available(name: str) -> None:
    schema = models_schema(name)
    assert schema["type"] == "object"


def test_schema_unknown_name() -> None:
    with pytest.raises(KeyError, match="未知 schema"):
        models_schema("nope")
