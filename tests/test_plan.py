"""plan 的硬规则校验、自动修正、本地贪心排片。"""

from __future__ import annotations

import pytest

from autocut.config import Config, PlanConfig
from autocut.models import (
    Analysis,
    AnalyzedClip,
    Cut,
    Edl,
    EdlSegment,
    Script,
    ScriptSegment,
    Shot,
    ShotRole,
)
from autocut.plan import plan_autofix, plan_draft, plan_validate


def _analysis() -> Analysis:
    return Analysis(
        clips=[
            AnalyzedClip(
                clip_id="c01",
                file="a.mp4",
                description="门口",
                duration=10.0,
                shots=[
                    Shot(
                        shot_id="c01_s1",
                        start=0.0,
                        end=10.0,
                        usable=[(1.0, 9.0)],
                        summary="超市门口推车进门",
                        role=[ShotRole.OPENING],
                        blur=0.1,
                        shake=0.1,
                    )
                ],
            ),
            AnalyzedClip(
                clip_id="c02",
                file="b.mp4",
                description="价格牌",
                duration=10.0,
                shots=[
                    Shot(
                        shot_id="c02_s1",
                        start=0.0,
                        end=10.0,
                        usable=[(0.5, 9.5)],
                        summary="黄油价格牌特写",
                        role=[ShotRole.DETAIL],
                        blur=0.2,
                        shake=0.1,
                    )
                ],
            ),
        ]
    )


def _script(*durations: float) -> Script:
    return Script(
        title="t",
        chars_per_sec=4.0,
        segments=[
            ScriptSegment(seg_id=i, text=f"第{i}段", est_duration=d)
            for i, d in enumerate(durations, start=1)
        ],
    )


def _edl(*specs: tuple[str, float, float]) -> Edl:
    return Edl(
        target_duration=60,
        segments=[
            EdlSegment(
                seg_id=i,
                cuts=[Cut.model_validate({"shot_id": s, "in": a, "out": b})],
            )
            for i, (s, a, b) in enumerate(specs, start=1)
        ],
    )


def test_valid_edl_passes() -> None:
    issues = plan_validate(_edl(("c01_s1", 1.0, 4.0)), _script(3.0), _analysis(), PlanConfig())
    assert issues == []


def test_out_of_usable_range_is_caught() -> None:
    issues = plan_validate(_edl(("c01_s1", 0.0, 3.0)), _script(3.0), _analysis(), PlanConfig())
    assert any(i.rule == "usable_range" for i in issues)


def test_unknown_shot_is_caught() -> None:
    issues = plan_validate(_edl(("nope_s1", 1.0, 4.0)), _script(3.0), _analysis(), PlanConfig())
    assert any(i.rule == "shot_exists" for i in issues)


def test_max_cut_is_caught() -> None:
    issues = plan_validate(_edl(("c01_s1", 1.0, 8.5)), _script(7.5), _analysis(), PlanConfig())
    assert any(i.rule == "max_cut" for i in issues)


def test_min_cut_relaxes_for_very_short_segment() -> None:
    # 段落本身只有 0.5 秒，不该因为单镜头下限 1.0 秒而无解
    issues = plan_validate(_edl(("c01_s1", 1.0, 1.5)), _script(0.5), _analysis(), PlanConfig())
    assert not any(i.rule == "min_cut" for i in issues)


def test_duration_drift_is_caught() -> None:
    issues = plan_validate(_edl(("c01_s1", 1.0, 5.0)), _script(3.0), _analysis(), PlanConfig())
    assert any(i.rule == "seg_tolerance" for i in issues)


def test_shot_reuse_is_caught() -> None:
    edl = _edl(("c01_s1", 1.0, 4.0), ("c01_s1", 5.0, 8.0))
    issues = plan_validate(edl, _script(3.0, 3.0), _analysis(), PlanConfig())
    assert any(i.rule == "reuse_shots" for i in issues)


def test_shot_reuse_allowed_when_configured() -> None:
    from dataclasses import replace

    edl = _edl(("c01_s1", 1.0, 4.0), ("c01_s1", 5.0, 8.0))
    cfg = replace(PlanConfig(), reuse_shots=True)
    issues = plan_validate(edl, _script(3.0, 3.0), _analysis(), cfg)
    assert not any(i.rule == "reuse_shots" for i in issues)


def test_seg_id_mismatch_short_circuits() -> None:
    issues = plan_validate(_edl(("c01_s1", 1.0, 4.0)), _script(3.0, 3.0), _analysis(), PlanConfig())
    assert len(issues) == 1
    assert issues[0].rule == "seg_ids"


def test_too_many_cuts_is_caught() -> None:
    analysis = _analysis()
    edl = Edl(
        target_duration=60,
        segments=[
            EdlSegment(
                seg_id=1,
                cuts=[
                    Cut.model_validate({"shot_id": "c01_s1", "in": 1.0, "out": 2.0}),
                    Cut.model_validate({"shot_id": "c02_s1", "in": 1.0, "out": 2.0}),
                    Cut.model_validate({"shot_id": "c01_s1", "in": 3.0, "out": 4.0}),
                    Cut.model_validate({"shot_id": "c02_s1", "in": 3.0, "out": 4.0}),
                ],
            )
        ],
    )
    issues = plan_validate(edl, _script(4.0), analysis, PlanConfig())
    assert any(i.rule == "max_cuts_per_segment" for i in issues)


def test_autofix_pulls_duration_back_into_tolerance() -> None:
    script = _script(3.0)
    analysis = _analysis()
    fixed, touched = plan_autofix(_edl(("c01_s1", 1.0, 6.0)), script, analysis, PlanConfig())

    assert touched == [1]
    assert fixed.segments[0].duration() == pytest.approx(3.0, abs=0.05)
    assert plan_validate(fixed, script, analysis, PlanConfig()) == []


def test_autofix_leaves_good_segments_untouched() -> None:
    edl = _edl(("c01_s1", 1.0, 4.0))
    fixed, touched = plan_autofix(edl, _script(3.0), _analysis(), PlanConfig())
    assert touched == []
    assert fixed.segments[0].cuts[0].in_ == 1.0


def test_draft_plan_passes_its_own_validation(cfg: Config) -> None:
    script = _script(4.0, 3.0, 5.0)
    analysis = _analysis()
    edl = plan_draft(script, analysis, cfg)

    assert [s.seg_id for s in edl.segments] == [1, 2, 3]
    issues = [
        i
        for i in plan_validate(edl, script, analysis, cfg.plan)
        # 只有两个镜头、三段文字，复用是预期行为
        if i.rule != "reuse_shots"
    ]
    assert issues == []


def test_draft_plan_prefers_opening_shot_first(cfg: Config) -> None:
    edl = plan_draft(_script(3.0, 3.0), _analysis(), cfg)
    assert edl.segments[0].cuts[0].shot_id == "c01_s1"


def test_draft_plan_matches_shots_to_segment_text(cfg: Config) -> None:
    """文字里提到哪个画面，就该配那个镜头，而不是只挑画质最好的。"""
    script = Script(
        title="t",
        chars_per_sec=4.0,
        segments=[
            # 第一段讲价格牌，对应的镜头画质分更差，但语义匹配要赢
            ScriptSegment(seg_id=1, text="黄油价格牌特写", est_duration=3.0, visual_hint=""),
            ScriptSegment(seg_id=2, text="超市门口推车进门", est_duration=3.0, visual_hint=""),
        ],
    )
    edl = plan_draft(script, _analysis(), cfg)
    assert edl.segments[0].cuts[0].shot_id == "c02_s1"
    assert edl.segments[1].cuts[0].shot_id == "c01_s1"


def test_draft_plan_uses_visual_hint_when_text_says_nothing(cfg: Config) -> None:
    script = Script(
        title="t",
        chars_per_sec=4.0,
        segments=[
            ScriptSegment(seg_id=1, text="这也太贵了", est_duration=3.0, visual_hint="黄油价格牌特写"),
        ],
    )
    edl = plan_draft(script, _analysis(), cfg)
    assert edl.segments[0].cuts[0].shot_id == "c02_s1"
