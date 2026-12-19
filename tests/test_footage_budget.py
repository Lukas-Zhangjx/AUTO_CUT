"""素材预算：告诉模型素材只撑得起多长的稿子。

这是实测踩出来的坑——不给预算时 Gemini 写了 54.6s 的稿配 26.1s 的素材，
排片只能把一个镜头切成 0.1 秒的碎片反复用，最后剩 26 条校验违规。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from autocut.config import Config
from autocut.models import Analysis, AnalyzedClip, Shot
from autocut.script import script_footage_budget, script_usable_seconds_of


def _analysis(*usables: list[tuple[float, float]]) -> Analysis:
    clips = []
    for i, usable in enumerate(usables, start=1):
        end = max(hi for _, hi in usable)
        clips.append(
            AnalyzedClip(
                clip_id=f"c{i:02d}",
                file=f"{i}.mp4",
                description=f"片段{i}",
                duration=end,
                shots=[
                    Shot(
                        shot_id=f"c{i:02d}_s1",
                        start=0.0,
                        end=end,
                        usable=usable,
                        summary=f"画面{i}",
                    )
                ],
            )
        )
    return Analysis(clips=clips)


def test_usable_seconds_sums_all_intervals() -> None:
    shot = Shot(shot_id="a", start=0.0, end=10.0, usable=[(1.0, 3.0), (5.0, 8.0)])
    assert script_usable_seconds_of(shot) == pytest.approx(5.0)


def test_usable_seconds_falls_back_to_whole_shot() -> None:
    shot = Shot(shot_id="a", start=0.0, end=10.0, usable=[])
    assert script_usable_seconds_of(shot) == pytest.approx(10.0)


def test_budget_caps_at_available_footage(cfg: Config) -> None:
    # 目标 60s，但素材只有 9s
    analysis = _analysis([(0.0, 3.0)], [(0.0, 3.0)], [(0.0, 3.0)])
    budget = script_footage_budget(analysis, cfg)

    assert budget["usable_seconds_total"] == pytest.approx(9.0)
    assert budget["shot_count"] == 3
    assert budget["max_script_seconds"] == pytest.approx(9.0)


def test_budget_uses_target_when_footage_is_plentiful(cfg: Config) -> None:
    analysis = _analysis([(0.0, 200.0)])
    budget = script_footage_budget(analysis, cfg)
    # 素材很多时不该超过目标时长
    assert budget["max_script_seconds"] == pytest.approx(cfg.script.target_duration)


def test_reuse_allowed_lifts_the_footage_ceiling(cfg: Config) -> None:
    analysis = _analysis([(0.0, 3.0)])
    reuse = replace(cfg, plan=replace(cfg.plan, reuse_shots=True))

    without = script_footage_budget(analysis, cfg)
    with_reuse = script_footage_budget(analysis, reuse)

    assert without["max_script_seconds"] == pytest.approx(3.0)
    assert with_reuse["max_script_seconds"] > without["max_script_seconds"]
    assert with_reuse["reuse_shots_allowed"] is True


def test_max_segments_keeps_each_segment_above_min_cut(cfg: Config) -> None:
    analysis = _analysis([(0.0, 5.0)], [(0.0, 5.0)])
    budget = script_footage_budget(analysis, cfg)
    # 10 秒素材、单镜头最短 1 秒 → 最多 10 段
    assert budget["max_segments"] == 10
    assert budget["max_script_seconds"] / budget["max_segments"] >= cfg.plan.min_cut


def test_budget_never_allows_zero_segments(cfg: Config) -> None:
    analysis = _analysis([(0.0, 0.4)])
    assert script_footage_budget(analysis, cfg)["max_segments"] >= 1


def test_budget_is_in_script_context(project, cfg: Config) -> None:
    from autocut.script import script_context

    ctx = script_context(project, _analysis([(0.0, 4.0)]), cfg)
    assert "footage_budget" in ctx
    assert ctx["footage_budget"]["max_script_seconds"] == pytest.approx(4.0)
    # 每个镜头的可用秒数也要给，否则模型没法逐段核对
    assert "usable" in ctx["shots"][0]
