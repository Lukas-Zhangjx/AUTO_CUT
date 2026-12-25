"""配音回填：画面迁就真实音频时长。

估算是每秒 4 个汉字，但真念起来有快有慢，TTS 各个音色语速也不同，
而且剪映之类的工具**不会**把语音拉伸去填满字幕格子。所以这条路是反过来的：
音频多长，那段画面就剪多长。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from autocut.config import Config
from autocut.models import (
    Analysis,
    AnalyzedClip,
    Cut,
    Edl,
    EdlSegment,
    Script,
    ScriptSegment,
    Shot,
)
from autocut.paths import ProjectPaths
from autocut.voice import (
    VoiceClip,
    VoiceError,
    voice_apply_durations,
    voice_cover_audio,
    voice_scan,
    voice_track_paths,
)
from tests.conftest import needs_ffmpeg


def _analysis() -> Analysis:
    return Analysis(
        clips=[
            AnalyzedClip(
                clip_id="c01", file="a.mp4", description="甲", duration=10.0,
                shots=[Shot(shot_id="c01_s1", start=0.0, end=10.0,
                            usable=[(1.0, 4.0)], summary="甲", blur=0.2, shake=0.2)],
            ),
            AnalyzedClip(
                clip_id="c02", file="b.mp4", description="乙", duration=10.0,
                shots=[Shot(shot_id="c02_s1", start=0.0, end=10.0,
                            usable=[(0.5, 9.5)], summary="乙", blur=0.3, shake=0.3)],
            ),
        ]
    )


def _script(*durations: float) -> Script:
    return Script(
        title="t", chars_per_sec=4.0,
        segments=[
            ScriptSegment(seg_id=i, text=f"第{i}段", est_duration=d, shot_id="c01_s1")
            for i, d in enumerate(durations, start=1)
        ],
    )


def _edl(*specs: tuple[str, float, float]) -> Edl:
    return Edl(
        target_duration=60,
        segments=[
            EdlSegment(seg_id=i, cuts=[Cut.model_validate(
                {"shot_id": s, "in": a, "out": b})])
            for i, (s, a, b) in enumerate(specs, start=1)
        ],
    )


# --------------------------------------------------------------------------
# 扫描与时长回填
# --------------------------------------------------------------------------


def test_scan_without_voice_dir_explains_what_to_do(
    project: ProjectPaths, cfg: Config
) -> None:
    import shutil

    shutil.rmtree(project.voice)
    with pytest.raises(VoiceError, match="01.m4a"):
        voice_scan(project, cfg)


def test_scan_with_empty_dir_lists_formats(project: ProjectPaths, cfg: Config) -> None:
    with pytest.raises(VoiceError, match="m4a"):
        voice_scan(project, cfg)


@needs_ffmpeg
def test_scan_reads_real_durations(project: ProjectPaths, cfg: Config) -> None:
    from autocut.ffmpeg import ffmpeg_make_test_audio

    ffmpeg_make_test_audio(project.voice / "01.m4a", 1.5)
    ffmpeg_make_test_audio(project.voice / "02.m4a", 2.5)

    clips = voice_scan(project, cfg)
    assert [c.seg_id for c in clips] == [1, 2]
    assert clips[0].duration == pytest.approx(1.5, abs=0.15)
    assert clips[1].duration == pytest.approx(2.5, abs=0.15)


@needs_ffmpeg
def test_scan_accepts_loose_file_names(project: ProjectPaths, cfg: Config) -> None:
    from autocut.ffmpeg import ffmpeg_make_test_audio

    # 剪映、语音备忘录导出的名字五花八门，只要带段号就该认
    ffmpeg_make_test_audio(project.voice / "seg_3.m4a", 1.0)
    ffmpeg_make_test_audio(project.voice / "1.wav", 1.0)

    assert [c.seg_id for c in voice_scan(project, cfg)] == [1, 3]


def test_apply_durations_overwrites_estimates() -> None:
    script = _script(3.0, 3.0)
    clips = [
        VoiceClip(seg_id=1, path=Path("1.m4a"), duration=4.8),
        VoiceClip(seg_id=2, path=Path("2.m4a"), duration=2.1),
    ]
    updated, missing = voice_apply_durations(script, clips)

    assert [s.est_duration for s in updated.segments] == [4.8, 2.1]
    assert missing == []
    # 绑定的镜头不能在回填中丢掉
    assert updated.segments[0].shot_id == "c01_s1"


def test_apply_durations_reports_missing_segments() -> None:
    script = _script(3.0, 3.0)
    clips = [VoiceClip(seg_id=1, path=Path("1.m4a"), duration=4.0)]
    updated, missing = voice_apply_durations(script, clips)

    assert missing == [2]
    # 没配音的段保持原估算，不要被清零
    assert updated.segments[1].est_duration == 3.0


# --------------------------------------------------------------------------
# 让画面盖住配音
# --------------------------------------------------------------------------


def test_cover_extends_beyond_usable_when_needed(cfg: Config) -> None:
    """usable 是保守裁剪，配音撑不住时可以吃掉掐掉的部分。"""
    # c01_s1 的 usable 只有 1.0–4.0（3 秒），但镜头本身有 10 秒
    edl = _edl(("c01_s1", 1.0, 4.0))
    script = _script(5.0)

    covered, short = voice_cover_audio(edl, script, _analysis(), cfg)

    assert short == []
    assert covered.segments[0].duration() == pytest.approx(5.0, abs=0.05)


def test_cover_pulls_in_a_spare_shot_when_one_shot_is_not_enough(cfg: Config) -> None:
    # 单镜头上限 6 秒，配音要 9 秒 → 必须再补一个镜头
    edl = _edl(("c01_s1", 1.0, 4.0))
    script = _script(9.0)

    covered, short = voice_cover_audio(edl, script, _analysis(), cfg)

    assert len(covered.segments[0].cuts) == 2
    assert {c.shot_id for c in covered.segments[0].cuts} == {"c01_s1", "c02_s1"}
    assert short == []


def test_cover_reports_segments_it_cannot_fill(cfg: Config) -> None:
    """素材就这么多的时候要说实话，不能假装盖住了。"""
    tiny = Analysis(
        clips=[
            AnalyzedClip(
                clip_id="c01", file="a.mp4", description="甲", duration=2.0,
                shots=[Shot(shot_id="c01_s1", start=0.0, end=2.0,
                            usable=[(0.0, 2.0)], summary="甲")],
            )
        ]
    )
    edl = _edl(("c01_s1", 0.0, 2.0))
    covered, short = voice_cover_audio(edl, _script(20.0), tiny, cfg)

    assert short == [1]
    assert covered.segments[0].duration() < 20.0


def test_cover_leaves_matching_segments_alone(cfg: Config) -> None:
    edl = _edl(("c01_s1", 1.0, 4.0))
    covered, short = voice_cover_audio(edl, _script(3.0), _analysis(), cfg)

    assert short == []
    assert covered.segments[0].cuts[0].in_ == 1.0
    assert covered.segments[0].cuts[0].out_ == 4.0


def test_cover_never_exceeds_max_cut(cfg: Config) -> None:
    edl = _edl(("c02_s1", 0.5, 2.0))
    covered, _ = voice_cover_audio(edl, _script(9.0), _analysis(), cfg)

    for cut in covered.segments[0].cuts:
        assert cut.duration <= cfg.plan.max_cut + 0.01


def test_cover_respects_a_larger_tolerance(cfg: Config) -> None:
    loose = replace(cfg, plan=replace(cfg.plan, seg_tolerance=2.0))
    edl = _edl(("c01_s1", 1.0, 4.0))
    covered, short = voice_cover_audio(edl, _script(4.5), _analysis(), loose)

    # 差 1.5 秒在 2 秒容差内，不该动它
    assert short == []
    assert covered.segments[0].duration() == pytest.approx(3.0)


# --------------------------------------------------------------------------
# 配音轨
# --------------------------------------------------------------------------


def test_track_paths_are_in_segment_order() -> None:
    from autocut.voice import VoiceReflowResult

    script = _script(1.0, 1.0)
    result = VoiceReflowResult(
        clips=[
            VoiceClip(seg_id=2, path=Path("b.m4a"), duration=1.0),
            VoiceClip(seg_id=1, path=Path("a.m4a"), duration=1.0),
        ],
        script=script, edl=_edl(("c01_s1", 1.0, 2.0)),
        missing=[], strained=[], warnings=[],
    )
    assert voice_track_paths(result, script) == [Path("a.m4a"), Path("b.m4a")]


def test_track_paths_refuses_when_a_segment_is_missing() -> None:
    """缺一段就会整条轨错位，宁可不混。"""
    from autocut.voice import VoiceReflowResult

    script = _script(1.0, 1.0)
    result = VoiceReflowResult(
        clips=[VoiceClip(seg_id=1, path=Path("a.m4a"), duration=1.0)],
        script=script, edl=_edl(("c01_s1", 1.0, 2.0)),
        missing=[2], strained=[], warnings=[],
    )
    assert voice_track_paths(result, script) is None


def test_cover_reuses_a_shot_rather_than_leaving_audio_bare(cfg: Config) -> None:
    """镜头全用完时宁可复用，也不要成片末尾有声无画。"""
    analysis = _analysis()
    # 两个镜头都已占用，第 2 段还差一截
    edl = Edl(
        target_duration=60,
        segments=[
            EdlSegment(seg_id=1, cuts=[Cut.model_validate(
                {"shot_id": "c02_s1", "in": 0.5, "out": 5.5})]),
            EdlSegment(seg_id=2, cuts=[Cut.model_validate(
                {"shot_id": "c01_s1", "in": 1.0, "out": 4.0})]),
        ],
    )
    script = Script(
        title="t", chars_per_sec=4.0,
        segments=[
            ScriptSegment(seg_id=1, text="甲", est_duration=5.0, shot_id="c02_s1"),
            ScriptSegment(seg_id=2, text="乙", est_duration=9.0, shot_id="c01_s1"),
        ],
    )

    covered, short = voice_cover_audio(edl, script, analysis, cfg)

    assert short == []
    assert covered.segments[1].duration() == pytest.approx(9.0, abs=0.05)
    # 没有空闲镜头，只能复用
    assert len(covered.segments[1].cuts) >= 2


# --------------------------------------------------------------------------
# 整条音轨切分（剪映只能整条导出）
# --------------------------------------------------------------------------


@needs_ffmpeg
def test_split_whole_track_by_pauses(
    project: ProjectPaths, cfg: Config, tmp_path: Path
) -> None:
    """剪映只能整条导出，得按停顿还原成一段一段。"""
    from autocut.ffmpeg import ffmpeg_make_test_audio
    from autocut.voice import voice_split_track

    track = _concat_with_gaps(tmp_path, [1.2, 2.0, 1.5], gap=0.6)
    script = _script(1.0, 1.0, 1.0)

    clips = voice_split_track(project, track, script, cfg)

    assert [c.seg_id for c in clips] == [1, 2, 3]
    # 切出来的长度应该接近原始的（前后各留了一点 pad）
    for clip, want in zip(clips, [1.2, 2.0, 1.5], strict=True):
        assert clip.duration == pytest.approx(want, abs=0.3)
    assert all(c.path.is_file() for c in clips)


@needs_ffmpeg
def test_split_count_mismatch_explains_which_knob_to_turn(
    project: ProjectPaths, cfg: Config, tmp_path: Path
) -> None:
    from autocut.voice import voice_split_track

    track = _concat_with_gaps(tmp_path, [1.0, 1.0], gap=0.6)
    with pytest.raises(VoiceError) as exc:
        voice_split_track(project, track, _script(1.0, 1.0, 1.0), cfg)

    message = str(exc.value)
    assert "切出 2 句" in message and "3 段" in message
    assert "silence_min" in message and "silence_db" in message


@needs_ffmpeg
def test_split_clears_stale_files_first(
    project: ProjectPaths, cfg: Config, tmp_path: Path
) -> None:
    """上次切的残留不能留着，否则 voice_scan 会读到旧的。"""
    from autocut.ffmpeg import ffmpeg_make_test_audio
    from autocut.voice import voice_split_track

    ffmpeg_make_test_audio(project.voice / "09.m4a", 1.0)
    track = _concat_with_gaps(tmp_path, [1.0, 1.0], gap=0.6)

    voice_split_track(project, track, _script(1.0, 1.0), cfg)

    assert not (project.voice / "09.m4a").exists()
    assert sorted(p.name for p in project.voice.glob("*.m4a")) == ["01.m4a", "02.m4a"]


def test_split_missing_track_is_reported(project: ProjectPaths, cfg: Config) -> None:
    from autocut.voice import voice_split_track

    with pytest.raises(VoiceError, match="找不到音轨"):
        voice_split_track(project, Path("/nope/whole.m4a"), _script(1.0), cfg)


def _concat_with_gaps(tmp_path: Path, durations: list[float], gap: float) -> Path:
    """拼一条「整条导出」的音轨：几句话中间夹静音。"""
    import subprocess

    parts: list[Path] = []
    for i, d in enumerate(durations, start=1):
        voice = tmp_path / f"u{i}.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", f"sine=frequency={200 + i * 70}:duration={d}", "-ar", "48000", str(voice)],
            check=True,
        )
        parts.append(voice)
        if i < len(durations):
            silence = tmp_path / f"g{i}.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                 "-i", f"anullsrc=r=48000:cl=mono:d={gap}", str(silence)],
                check=True,
            )
            parts.append(silence)

    listing = tmp_path / "list.txt"
    listing.write_text("".join(f"file '{p}'\n" for p in parts), encoding="utf-8")
    out = tmp_path / "whole.m4a"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
         "-i", str(listing), "-c:a", "aac", str(out)],
        check=True,
    )
    return out
