"""analyze 的本地部分：镜头切分和质量分。

用 OpenCV 直接写出测试视频，所以只需要 OpenCV + PySceneDetect，不需要 ffmpeg。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from autocut.analyze import _detect_cuts, _frame_times, _merge_short_spans, analyze_shot_metrics
from autocut.config import AnalyzeConfig

cv2 = pytest.importorskip("cv2", reason="需要 OpenCV")
np = pytest.importorskip("numpy")

FPS = 15
WIDTH, HEIGHT = 320, 240


def _write_video(path: Path, halves: tuple[str, str], seconds: float = 4.0) -> Path:
    """写一段前后两半画面明显不同的视频。

    参数：
        path:    输出路径
        halves:  每一半的画面类型，sharp（清晰图形）| blur（模糊）| noise（随机噪点）
        seconds: 总时长
    返回：path
    """
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), FPS, (WIDTH, HEIGHT))
    assert writer.isOpened(), "OpenCV 打不开 mp4v 编码器"

    rng = np.random.default_rng(0)
    total = int(FPS * seconds)
    try:
        for i in range(total):
            kind = halves[0] if i < total // 2 else halves[1]
            frame = np.zeros((HEIGHT, WIDTH, 3), np.uint8)
            if kind == "noise":
                frame = (rng.random((HEIGHT, WIDTH, 3)) * 255).astype(np.uint8)
            else:
                cv2.rectangle(frame, (20, 20), (120, 120), (255, 255, 255), -1)
                cv2.putText(
                    frame, str(i), (150, 120), cv2.FONT_HERSHEY_SIMPLEX, 2, (255, 255, 255), 3
                )
                if kind == "blur":
                    frame = cv2.GaussianBlur(frame, (31, 31), 0)
            writer.write(frame)
    finally:
        writer.release()
    return path


def test_detect_cuts_finds_the_visual_change(tmp_path: Path) -> None:
    video = _write_video(tmp_path / "two.mp4", ("sharp", "noise"))
    spans = _detect_cuts(video, AnalyzeConfig(), 4.0)

    assert len(spans) == 2
    assert spans[0][0] == 0.0
    # 切点应该落在中间附近
    assert 1.5 < spans[0][1] < 2.5
    assert spans[1][1] == pytest.approx(4.0, abs=0.2)


def test_detect_cuts_returns_whole_clip_without_changes(tmp_path: Path) -> None:
    video = _write_video(tmp_path / "flat.mp4", ("sharp", "sharp"))
    spans = _detect_cuts(video, AnalyzeConfig(), 4.0)
    # 空镜素材整段没有切点，这是正常情况，不是错误
    assert len(spans) >= 1
    assert spans[0][0] == 0.0


def test_metrics_are_in_range(tmp_path: Path) -> None:
    video = _write_video(tmp_path / "m.mp4", ("sharp", "sharp"))
    metrics = analyze_shot_metrics(video, 0.0, 4.0)
    assert 0.0 <= metrics.blur <= 1.0
    assert 0.0 <= metrics.shake <= 1.0


def test_blurred_footage_scores_blurrier(tmp_path: Path) -> None:
    sharp = analyze_shot_metrics(_write_video(tmp_path / "s.mp4", ("sharp", "sharp")), 0.0, 4.0)
    blurry = analyze_shot_metrics(_write_video(tmp_path / "b.mp4", ("blur", "blur")), 0.0, 4.0)
    assert blurry.blur > sharp.blur


def test_noisy_footage_scores_shakier(tmp_path: Path) -> None:
    still = analyze_shot_metrics(_write_video(tmp_path / "q.mp4", ("sharp", "sharp")), 0.0, 4.0)
    noisy = analyze_shot_metrics(_write_video(tmp_path / "n.mp4", ("noise", "noise")), 0.0, 4.0)
    assert noisy.shake > still.shake


def test_unreadable_video_is_reported(tmp_path: Path) -> None:
    from autocut.analyze import AnalyzeError

    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")
    with pytest.raises(AnalyzeError):
        analyze_shot_metrics(broken, 0.0, 1.0)


# --------------------------------------------------------------------------
# 纯计算部分
# --------------------------------------------------------------------------


def test_short_spans_are_merged() -> None:
    spans = [(0.0, 0.4), (0.4, 0.7), (0.7, 5.0)]
    merged = _merge_short_spans(spans, min_len=1.0, duration=5.0)
    assert merged == [(0.0, 5.0)]


def test_trailing_short_span_is_merged_back() -> None:
    merged = _merge_short_spans([(0.0, 4.0), (4.0, 4.2)], min_len=1.0, duration=4.2)
    assert merged == [(0.0, 4.2)]


def test_long_spans_are_kept() -> None:
    merged = _merge_short_spans([(0.0, 2.0), (2.0, 5.0)], min_len=1.0, duration=5.0)
    assert merged == [(0.0, 2.0), (2.0, 5.0)]


def test_merge_never_exceeds_duration() -> None:
    merged = _merge_short_spans([(0.0, 9.9)], min_len=1.0, duration=4.0)
    assert merged[-1][1] <= 4.0


def test_frame_times_span_the_shot() -> None:
    times = _frame_times(2.0, 8.0, 3)
    assert len(times) == 3
    assert 2.0 < times[0] < times[1] < times[2] < 8.0


def test_frame_times_for_very_short_shot() -> None:
    # 太短的镜头只取中间一帧，避免首尾挨在一起
    assert _frame_times(1.0, 1.2, 3) == [1.1]
