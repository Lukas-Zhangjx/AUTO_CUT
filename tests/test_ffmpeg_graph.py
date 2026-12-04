"""ffmpeg 命令与 filtergraph 的拼装逻辑。

这些是纯字符串计算，不起 FFmpeg 进程，所以不需要装 ffmpeg。
真的能不能跑由 test_e2e 负责。
"""

from __future__ import annotations

import re

import pytest

from autocut.config import IngestConfig, RenderConfig
from autocut.ffmpeg import MediaInfo, _build_render_graph, _vertical_filter
from autocut.models import Cut, Edl, EdlSegment, Transition


def _info(width: int, height: int, rotation: int = 0, is_hdr: bool = False) -> MediaInfo:
    return MediaInfo(
        duration=10.0,
        width=width,
        height=height,
        fps=30.0,
        rotation=rotation,
        is_hdr=is_hdr,
        has_audio=True,
    )


def _nums(text: str, prefix: str) -> list[int]:
    """从滤镜串里抠出某个滤镜开头的数字参数（遇到非数字参数就停）。"""
    match = re.search(rf"{prefix}=([\d:]+)", text)
    assert match, f"{prefix} 不在 {text}"
    return [int(x) for x in match.group(1).split(":") if x]


# --------------------------------------------------------------------------
# 转竖屏
# --------------------------------------------------------------------------


def test_portrait_source_scales_by_width() -> None:
    cfg = IngestConfig()
    vf = _vertical_filter(_info(1080, 1920), cfg, 0.5)
    assert "scale=1080:1920" in vf
    # 本来就是 9:16，不该裁掉任何东西
    assert _nums(vf, "crop")[:2] == [1080, 1920]
    assert vf.endswith("format=yuv420p")


def test_taller_than_target_is_cropped_vertically_centered() -> None:
    cfg = IngestConfig()
    vf = _vertical_filter(_info(1080, 2400), cfg, 0.5)
    w, h, x, y = _nums(vf, "crop")
    assert (w, h) == (1080, 1920)
    assert x == 0
    assert y > 0  # 垂直居中裁，上下各切掉一些


def test_landscape_source_is_cropped_by_focus_x() -> None:
    cfg = IngestConfig()
    # 1920x1080 按高度铺满后宽 3414，目标宽 1080
    center = _nums(_vertical_filter(_info(1920, 1080), cfg, 0.5), "crop")
    left = _nums(_vertical_filter(_info(1920, 1080), cfg, 0.0), "crop")
    right = _nums(_vertical_filter(_info(1920, 1080), cfg, 1.0), "crop")

    assert left[2] == 0
    assert center[2] > left[2]
    assert right[2] > center[2]
    # 裁切起点不能越过右边界
    scaled_w = _nums(_vertical_filter(_info(1920, 1080), cfg, 1.0), "scale")[0]
    assert right[2] <= scaled_w - 1080


def test_crop_offsets_are_even() -> None:
    cfg = IngestConfig()
    for focus in (0.0, 0.17, 0.33, 0.5, 0.81, 1.0):
        crop = _nums(_vertical_filter(_info(1920, 1080), cfg, focus), "crop")
        assert crop[2] % 2 == 0, f"focus_x={focus} 裁切起点必须是偶数"


def test_scaled_dimensions_are_even_and_cover_target() -> None:
    cfg = IngestConfig()
    # 奇怪的比例也不能出现奇数尺寸，否则 yuv420p 编不了
    for src in [(1125, 2001), (1001, 1333), (1437, 1080)]:
        vf = _vertical_filter(_info(*src), cfg, 0.5)
        scale = _nums(vf, "scale")
        assert all(v % 2 == 0 for v in scale), f"{src} → scale={scale}"
        assert scale[0] >= cfg.width and scale[1] >= cfg.height, f"{src} → scale={scale}"


def test_rotated_source_uses_display_dimensions() -> None:
    cfg = IngestConfig()
    # 竖拍 iPhone：元数据是 1920x1080 + rotation 90，显示出来是竖的
    vf = _vertical_filter(_info(1920, 1080, rotation=90), cfg, 0.5)
    assert "scale=1080:1920" in vf


def test_hdr_source_gets_tone_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    import autocut.ffmpeg as mod

    monkeypatch.setattr(mod, "_available_filter_names", {"zscale", "tonemap", "scale", "crop"})
    vf = _vertical_filter(_info(1080, 1920, is_hdr=True), IngestConfig(), 0.5)
    assert "tonemap" in vf
    assert "zscale=t=linear" in vf
    # tone mapping 链自己结尾就转了 yuv420p，不该再加一次
    assert vf.count("format=yuv420p") == 1


def test_hdr_without_zscale_errors_with_both_ways_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有 libzimg 时不要抛 ffmpeg 的 "No such filter"，要说清怎么办。"""
    import autocut.ffmpeg as mod

    monkeypatch.setattr(mod, "_available_filter_names", {"tonemap", "scale", "crop"})
    with pytest.raises(mod.FFmpegError) as exc:
        _vertical_filter(_info(1080, 1920, is_hdr=True), IngestConfig(), 0.5)

    message = str(exc.value)
    assert "ffmpeg-full" in message
    assert 'hdr = "skip"' in message


def test_hdr_skip_mode_processes_as_sdr(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    import autocut.ffmpeg as mod

    monkeypatch.setattr(mod, "_available_filter_names", {"tonemap", "scale", "crop"})
    cfg = replace(IngestConfig(), hdr="skip")
    vf = _vertical_filter(_info(1080, 1920, is_hdr=True), cfg, 0.5)

    assert "zscale" not in vf
    assert "tonemap" not in vf
    # 跳过转换也要保证输出是能编码的像素格式
    assert vf.endswith("format=yuv420p")


def test_sdr_source_has_no_tone_mapping() -> None:
    assert "tonemap" not in _vertical_filter(_info(1080, 1920), IngestConfig(), 0.5)


def test_fps_is_normalized() -> None:
    cfg = IngestConfig()
    assert f"fps={cfg.fps}" in _vertical_filter(_info(1080, 1920), cfg, 0.5)


# --------------------------------------------------------------------------
# 出片 filtergraph
# --------------------------------------------------------------------------


def _edl(*segments: list[tuple[str, float, float]], transition: str = "cut") -> Edl:
    return Edl(
        target_duration=60,
        segments=[
            EdlSegment(
                seg_id=i,
                cuts=[
                    Cut.model_validate({"shot_id": s, "in": a, "out": b}) for s, a, b in cuts
                ],
                transition=Transition(transition) if i > 1 else Transition.CUT,
            )
            for i, cuts in enumerate(segments, start=1)
        ],
    )


def test_single_cut_graph(tmp_path) -> None:
    proxy = tmp_path / "c01.mp4"
    inputs, graph, vlabel, alabel = _build_render_graph(
        _edl([("c01_s1", 1.0, 4.0)]), {"c01_s1": proxy}, RenderConfig()
    )
    assert inputs == ["-i", str(proxy)]
    assert "trim=start=1.000:end=4.000" in graph
    assert "split" not in graph  # 只用一次不需要分流
    assert (vlabel, alabel) == ("v0", "a0")


def test_each_proxy_is_opened_once(tmp_path) -> None:
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    inputs, _, _, _ = _build_render_graph(
        _edl(
            [("c01_s1", 1.0, 3.0)],
            [("c02_s1", 1.0, 3.0)],
            [("c01_s2", 4.0, 6.0)],
        ),
        {"c01_s1": a, "c01_s2": a, "c02_s1": b},
        RenderConfig(),
    )
    # 同一个代理文件被两个镜头用到，仍然只作为一个输入打开
    assert inputs.count("-i") == 2
    assert inputs == ["-i", str(a), "-i", str(b)]


def test_reused_input_gets_explicit_split(tmp_path) -> None:
    proxy = tmp_path / "a.mp4"
    _, graph, _, _ = _build_render_graph(
        _edl([("c01_s1", 1.0, 3.0)], [("c01_s2", 4.0, 6.0)]),
        {"c01_s1": proxy, "c01_s2": proxy},
        RenderConfig(),
    )
    # 一个输出 pad 只能接一个输入 pad，复用必须显式分流
    assert "[0:v]split=2[sv0_0][sv0_1]" in graph
    assert "[0:a]asplit=2[sa0_0][sa0_1]" in graph
    assert graph.count("[0:v]") == 1
    assert graph.count("[0:a]") == 1


def test_cut_transition_uses_concat(tmp_path) -> None:
    proxy = tmp_path / "a.mp4"
    _, graph, vlabel, _ = _build_render_graph(
        _edl([("s1", 1.0, 3.0)], [("s2", 1.0, 3.0)]),
        {"s1": proxy, "s2": tmp_path / "b.mp4"},
        RenderConfig(),
    )
    assert "concat=n=2:v=1:a=1" in graph
    assert "xfade" not in graph
    assert vlabel == "xv1"


def test_xfade_transition_sets_offset(tmp_path) -> None:
    cfg = RenderConfig(transition="xfade", xfade_duration=0.2)
    _, graph, _, _ = _build_render_graph(
        _edl([("s1", 0.0, 3.0)], [("s2", 0.0, 3.0)], transition="xfade"),
        {"s1": tmp_path / "a.mp4", "s2": tmp_path / "b.mp4"},
        cfg,
    )
    # 第一段 3 秒，淡化 0.2 秒 → offset 应该是 2.8
    assert "xfade=transition=fade:duration=0.200:offset=2.800" in graph
    assert "acrossfade=d=0.200" in graph


def test_xfade_falls_back_to_cut_when_cuts_too_short(tmp_path) -> None:
    cfg = RenderConfig(transition="xfade", xfade_duration=0.2)
    _, graph, _, _ = _build_render_graph(
        _edl([("s1", 0.0, 0.25)], [("s2", 0.0, 0.25)], transition="xfade"),
        {"s1": tmp_path / "a.mp4", "s2": tmp_path / "b.mp4"},
        cfg,
    )
    # 0.25 秒的 cut 淡化 0.2 秒会被吃掉大半，退回硬切
    assert "xfade" not in graph
    assert "concat" in graph


def test_xfade_only_applies_at_segment_head(tmp_path) -> None:
    cfg = RenderConfig(transition="xfade", xfade_duration=0.2)
    _, graph, _, _ = _build_render_graph(
        _edl([("s1", 0.0, 3.0), ("s2", 0.0, 3.0)], [("s3", 0.0, 3.0)], transition="xfade"),
        {
            "s1": tmp_path / "a.mp4",
            "s2": tmp_path / "b.mp4",
            "s3": tmp_path / "c.mp4",
        },
        cfg,
    )
    # 段内的两个 cut 之间永远是硬切，只有段与段之间才淡化
    assert graph.count("xfade=") == 1
    assert graph.count("concat=") == 1


def test_unknown_shot_is_rejected(tmp_path) -> None:
    from autocut.ffmpeg import FFmpegError

    with pytest.raises(FFmpegError, match="找不到"):
        _build_render_graph(_edl([("nope", 1.0, 3.0)]), {}, RenderConfig())


# --------------------------------------------------------------------------
# 滤镜可用性
# --------------------------------------------------------------------------


def test_parse_filter_names() -> None:
    from autocut.ffmpeg import _parse_filter_names

    sample = """Filters:
  T.. = Timeline support
  ..C = Command support
 ... afade             A->A       Fade in/out input audio.
 ..C drawtext          V->V       Draw text on top of video frames.
 TSC xfade             VV->V      Cross fade one video with another video.
 ... anullsrc          |->A       Null audio source.
"""
    names = _parse_filter_names(sample)
    # 认 "V->V" 这一列，所以标志位列的格式变了也不受影响
    assert {"afade", "drawtext", "xfade", "anullsrc"} <= names
    assert "Filters" not in names
    assert "=" not in names
    assert "T.." not in names


def test_parse_filter_names_on_empty_output() -> None:
    from autocut.ffmpeg import _parse_filter_names

    assert _parse_filter_names("") == set()


def test_unknown_filter_list_is_treated_as_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    import autocut.ffmpeg as mod

    # 问不出来时宁可认为支持，让 ffmpeg 自己报错，也不要悄悄少烧一层字幕
    monkeypatch.setattr(mod, "_available_filter_names", set())
    assert mod.ffmpeg_has_filter("ass") is True


def test_known_filter_list_is_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    import autocut.ffmpeg as mod

    monkeypatch.setattr(mod, "_available_filter_names", {"ass", "xfade"})
    assert mod.ffmpeg_has_filter("ass") is True
    assert mod.ffmpeg_has_filter("drawtext") is False


def test_burning_without_libass_fails_with_a_usable_message(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有 libass 时要在起 ffmpeg 之前就报错，并告诉用户怎么绕过。"""
    import autocut.ffmpeg as mod

    monkeypatch.setattr(mod, "_available_filter_names", {"xfade", "loudnorm"})
    ass = tmp_path / "s.ass"
    ass.write_text("[Script Info]\n", encoding="utf-8")

    with pytest.raises(mod.FFmpegError, match="--subs none"):
        mod.ffmpeg_render_edl(
            edl=_edl([("s1", 0.0, 2.0)]),
            proxy_of_shot={"s1": tmp_path / "a.mp4"},
            dst=tmp_path / "out.mp4",
            cfg=RenderConfig(),
            ass_path=ass,
        )
