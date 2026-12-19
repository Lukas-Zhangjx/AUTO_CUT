"""质量分的刻度：真实素材上不能挤成一团，也不能触顶。

实测的毛病是：圣诞市场夜景七段素材，拉普拉斯方差 21–67，
线性除以 500 全落在 0.87–0.96（看着像全糊，其实画面清楚），
帧差除以 40 有两段直接爆到 1.0，排片拿它排不出先后。
"""

from __future__ import annotations

import pytest

from autocut.analyze import _log_score

# 实测值：圣诞市场夜景七段素材
NIGHT_VARIANCES = [47.1, 66.6, 38.6, 26.9, 36.4, 20.6, 59.5]
NIGHT_FRAME_DIFFS = [20.0, 36.2, 14.4, 44.3, 18.0, 39.8, 29.1]

SHARP_REFERENCE = 2000.0
SHAKE_REFERENCE = 120.0


def test_zero_maps_to_zero() -> None:
    assert _log_score(0.0, 100.0) == pytest.approx(0.0)


def test_reference_maps_to_one() -> None:
    assert _log_score(100.0, 100.0) == pytest.approx(1.0)


def test_above_reference_is_clamped() -> None:
    assert _log_score(10_000.0, 100.0) == 1.0


def test_negative_is_treated_as_zero() -> None:
    assert _log_score(-5.0, 100.0) == pytest.approx(0.0)


def test_bad_reference_is_rejected() -> None:
    with pytest.raises(ValueError, match="reference"):
        _log_score(1.0, 0.0)


def test_monotonic() -> None:
    scores = [_log_score(v, SHARP_REFERENCE) for v in (1, 10, 100, 1000)]
    assert scores == sorted(scores)


def test_night_blur_scores_do_not_saturate() -> None:
    scores = [1.0 - _log_score(v, SHARP_REFERENCE) for v in NIGHT_VARIANCES]
    # 线性刻度下这批素材全在 0.87 以上，等于在说"全糊"
    assert max(scores) < 0.75, f"夜景素材不该一律判成很糊：{scores}"
    assert min(scores) > 0.0


def test_night_blur_scores_stay_distinguishable() -> None:
    scores = [1.0 - _log_score(v, SHARP_REFERENCE) for v in NIGHT_VARIANCES]
    spread = max(scores) - min(scores)
    # 线性刻度下这批素材的跨度只有 0.09，排片基本排不出先后
    assert spread > 0.12, f"同一批素材的区分度太小：{spread:.3f}"


def test_night_shake_scores_never_hit_the_ceiling() -> None:
    scores = [_log_score(d, SHAKE_REFERENCE) for d in NIGHT_FRAME_DIFFS]
    assert max(scores) < 1.0, f"手持素材不该抖到满分：{scores}"


def test_ordering_is_preserved_from_raw_values() -> None:
    """排片只看相对先后，刻度换了之后顺序必须一致。"""
    raw_order = sorted(range(len(NIGHT_VARIANCES)), key=lambda i: NIGHT_VARIANCES[i])
    scored = [1.0 - _log_score(v, SHARP_REFERENCE) for v in NIGHT_VARIANCES]
    # 方差越大越清楚 → blur 分越小，所以顺序正好相反
    score_order = sorted(range(len(scored)), key=lambda i: -scored[i])
    assert raw_order == score_order


def test_daylight_footage_still_scores_well() -> None:
    # 白天清晰素材的方差轻松过千，应该给出很低的模糊分
    assert 1.0 - _log_score(1500.0, SHARP_REFERENCE) < 0.05
