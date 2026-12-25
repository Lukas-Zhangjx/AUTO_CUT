"""FFmpeg / ffprobe 封装：项目里唯一允许起 FFmpeg 子进程的地方。

所有调用都带有限超时并把 stderr 原样带进异常消息，方便定位参数问题。
其他模块只通过本模块的公开函数处理视频，不自己拼命令行。

依赖：config（读参数）、models（读 Edl）。不依赖任何流水线模块。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import IngestConfig, RenderConfig
from .models import Edl, Transition

# HDR 的 color transfer 标记，命中其一就要做 tone mapping
_HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}

# 烧字幕用的字体，优先中文字体；macOS 自带 PingFang SC。
# 字体名写进 ASS 文件，由 libass 通过 fontconfig 解析，找不到时自动回退。
SUBTITLE_FONT = "PingFang SC"

# drawtext 需要显式字体文件，macOS 上没有默认值；按顺序找第一个存在的
_DRAWTEXT_FONTS = (
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial.ttf",
)


# ffmpeg -filters 的结果缓存：进程内只问一次
_available_filter_names: set[str] | None = None


def _find_drawtext_font() -> str | None:
    """返回第一个存在的字体文件路径，都找不到时返回 None。"""
    return next((p for p in _DRAWTEXT_FONTS if Path(p).is_file()), None)


def _parse_filter_names(text: str) -> set[str]:
    """从 `ffmpeg -filters` 的输出里抠出滤镜名。

    每行形如 " ..C drawtext          V->V       Draw text on top of video frames."
    标志位那一列的格式各版本不一样，所以不去匹配它；
    认 "V->V" 这种输入输出签名，取它前面那一列作为名字。

    参数：
        text: ffmpeg -filters 的输出
    返回：滤镜名集合
    """
    names: set[str] = set()
    for line in text.splitlines():
        parts = line.split()
        index = next((i for i, part in enumerate(parts) if "->" in part), None)
        if index is None or index == 0:
            continue
        name = parts[index - 1]
        if re.fullmatch(r"[A-Za-z0-9_]+", name):
            names.add(name)
    return names


def ffmpeg_has_filter(name: str) -> bool:
    """当前这份 ffmpeg 支持某个滤镜吗。

    各发行版的编译选项不一样（Homebrew 的 ffmpeg 9.1 就没有 drawtext），
    用可选滤镜前先问一声，别直接让命令失败。

    问不出来时（列表读空、命令起不来）一律回答「支持」：
    这种情况下让 ffmpeg 自己报错，比误判成不支持、悄悄少做一件事要好。

    参数：
        name: 滤镜名
    返回：支持与否
    """
    global _available_filter_names
    if _available_filter_names is None:
        try:
            proc = subprocess.run(
                ["ffmpeg", "-hide_banner", "-filters"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            # 不同版本把这个列表写到 stdout 或 stderr，两边都收
            _available_filter_names = _parse_filter_names(f"{proc.stdout}\n{proc.stderr}")
        except (OSError, subprocess.SubprocessError):
            _available_filter_names = set()

    if not _available_filter_names:
        return True
    return name in _available_filter_names


class FFmpegError(RuntimeError):
    """FFmpeg / ffprobe 调用失败或超时。"""


@dataclass(frozen=True)
class MediaInfo:
    """ffprobe 读出的媒体信息。"""

    duration: float
    width: int
    height: int
    fps: float
    rotation: int
    is_hdr: bool
    has_audio: bool

    @property
    def display_width(self) -> int:
        """考虑旋转后的显示宽度：竖拍的 iPhone 素材元数据里常常是横的。"""
        return self.height if abs(self.rotation) in (90, 270) else self.width

    @property
    def display_height(self) -> int:
        """考虑旋转后的显示高度。"""
        return self.width if abs(self.rotation) in (90, 270) else self.height


def ffmpeg_require_binaries() -> None:
    """检查 ffmpeg 和 ffprobe 是否在 PATH 里。

    返回：无
    抛出：FFmpegError（缺少二进制，消息里给出安装命令）
    """
    missing = [name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None]
    if missing:
        raise FFmpegError(
            f"找不到 {'、'.join(missing)}。请先安装：brew install ffmpeg"
        )


def _run(cmd: list[str], timeout: int, what: str) -> subprocess.CompletedProcess[str]:
    """跑一条 FFmpeg 系命令。

    参数：
        cmd:     完整命令行
        timeout: 超时秒数，禁止无限等待
        what:    出错消息里的步骤名
    返回：CompletedProcess
    抛出：FFmpegError（非零退出或超时）
    """
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegError(f"{what} 超时（{timeout}s）：{' '.join(cmd[:6])} ...") from exc
    except FileNotFoundError as exc:
        raise FFmpegError(f"{what} 失败：找不到 {cmd[0]}，请先 brew install ffmpeg") from exc

    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-12:])
        raise FFmpegError(f"{what} 失败（exit {proc.returncode}）：\n{tail}")
    return proc


def _parse_fps(value: str | None) -> float:
    """把 ffprobe 的 "30000/1001" 形式解析成浮点帧率，解析不了时退回 30。"""
    if not value or "/" not in value:
        try:
            return float(value) if value else 30.0
        except ValueError:
            return 30.0
    num, den = value.split("/", 1)
    try:
        den_f = float(den)
        return float(num) / den_f if den_f else 30.0
    except ValueError:
        return 30.0


def _parse_rotation(stream: dict) -> int:
    """从 stream 里读旋转角：新版 ffprobe 放在 side_data_list，老版放在 tags。"""
    for side in stream.get("side_data_list", []) or []:
        if "rotation" in side:
            # ffprobe 给的是负角度（-90 表示顺时针转 90）
            return int(round(float(side["rotation"]))) % 360
    tag = (stream.get("tags") or {}).get("rotate")
    if tag:
        try:
            return int(round(float(tag))) % 360
        except ValueError:
            return 0
    return 0


def ffmpeg_probe(path: Path, cfg: IngestConfig) -> MediaInfo:
    """读取媒体信息。

    参数：
        path: 视频文件
        cfg:  ingest 配置，用它的 probe_timeout
    返回：MediaInfo
    抛出：FFmpegError（文件读不了或没有视频轨）
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    proc = _run(cmd, cfg.probe_timeout, f"ffprobe {path.name}")

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise FFmpegError(f"ffprobe {path.name} 输出不是合法 JSON") from exc

    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise FFmpegError(f"{path.name} 里没有视频轨")

    # 容器时长比流时长更可靠（变帧率素材的流时长常常缺失）
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0.0)
    if duration <= 0:
        raise FFmpegError(f"{path.name} 时长读不出来，文件可能损坏")

    return MediaInfo(
        duration=duration,
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=_parse_fps(video.get("avg_frame_rate") or video.get("r_frame_rate")),
        rotation=_parse_rotation(video),
        is_hdr=(video.get("color_transfer") or "").lower() in _HDR_TRANSFERS,
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
    )


def ffmpeg_probe_duration(path: Path, timeout: int = 60) -> float:
    """只读时长，不要求文件里有视频轨。

    ffmpeg_probe 是给素材用的，没有视频轨会报错；配音是纯音频，用这个。

    参数：
        path:    媒体文件
        timeout: 超时秒数
    返回：时长（秒）
    抛出：FFmpegError（读不出时长）
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-print_format", "json",
        str(path),
    ]
    proc = _run(cmd, timeout, f"ffprobe {path.name}")
    try:
        data = json.loads(proc.stdout)
        duration = float(data.get("format", {}).get("duration") or 0.0)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise FFmpegError(f"{path.name} 时长读不出来") from exc

    if duration <= 0:
        raise FFmpegError(f"{path.name} 时长为 0，文件可能损坏")
    return duration


def _even_at_least(value: float, floor: int) -> int:
    """向上取到不小于 floor 的偶数：H.264 的 yuv420p 要求宽高都是偶数。"""
    out = int(-(-value // 1))  # ceil
    if out % 2:
        out += 1
    return max(out, floor if floor % 2 == 0 else floor + 1)


def _vertical_filter(
    info: MediaInfo,
    cfg: IngestConfig,
    focus_x: float,
) -> str:
    """拼出「转竖屏 + 可选 tone mapping」的滤镜链。

    横屏素材先按高度缩放再按 focus_x 裁出 9:16；竖屏素材按宽度缩放后垂直居中裁。
    缩放后的尺寸和裁切起点都在这里用源文件尺寸算成具体数字，
    不往 filtergraph 里塞 max()/min() 表达式——表达式里的逗号要转义，
    而转义规则在引号内外不一致，很容易出玄学问题。

    参数：
        info:    源文件信息（用考虑旋转后的显示尺寸）
        cfg:     ingest 配置（目标分辨率、帧率、HDR 策略）
        focus_x: 主体横向位置，0 左 1 右；没有分析结果时传 0.5
    返回：ffmpeg -vf 的滤镜字符串
    抛出：FFmpegError（素材是 HDR、要求 tone mapping，但这份 ffmpeg 没有 zscale）
    """
    w, h = cfg.width, cfg.height
    src_w = max(info.display_width, 1)
    src_h = max(info.display_height, 1)
    chain: list[str] = []

    tone_mapped = False
    if info.is_hdr:
        # HDR → SDR 要先把 PQ/HLG 转成线性光，这一步只有 zscale（libzimg）能做：
        # colorspace 滤镜的 itrc 不认 smpte2084 和 arib-std-b67，没有替代品。
        if ffmpeg_has_filter("zscale"):
            # 转线性光 → tonemap → 回到 BT.709，少了哪一步颜色都会发灰
            chain.append(
                "zscale=t=linear:npl=100,format=gbrpf32le,"
                "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
                "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
            )
            tone_mapped = True
        elif cfg.hdr == "skip":
            # 用户明确选了跳过：直接按 SDR 处理，颜色会发灰，但流程能往下走
            pass
        else:
            raise FFmpegError(
                "素材是 HDR，但这份 ffmpeg 没编 libzimg（缺 zscale 滤镜），做不了色彩转换。"
                "两条路：装一份带 libzimg 的 ffmpeg（brew install ffmpeg-full，要从源码编很久），"
                '或在 config.toml 里设 [ingest] hdr = "skip" 跳过 tone mapping'
                "（HDR 素材的颜色会发灰）。"
            )

    if src_w * h > src_h * w:
        # 比目标更宽（横屏）：按高度铺满，再按 focus_x 横向裁切
        scaled_w = _even_at_least(src_w * h / src_h, w)
        chain.append(f"scale={scaled_w}:{h}:flags=lanczos")
        # 裁切起点 = 主体中心 - 半个目标宽度，夹到 [0, scaled_w - w]，并取偶数
        offset = int(round(scaled_w * focus_x - w / 2))
        offset = max(0, min(scaled_w - w, offset))
        chain.append(f"crop={w}:{h}:{offset - offset % 2}:0")
    else:
        # 比目标更窄或等比（竖屏）：按宽度铺满，再垂直居中裁
        scaled_h = _even_at_least(src_h * w / src_w, h)
        chain.append(f"scale={w}:{scaled_h}:flags=lanczos")
        offset = (scaled_h - h) // 2
        chain.append(f"crop={w}:{h}:0:{offset - offset % 2}")

    chain.append(f"fps={cfg.fps}")
    chain.append("setsar=1")
    # tone mapping 那条链自己结尾已经转成 yuv420p 了，别重复加
    if not tone_mapped:
        chain.append("format=yuv420p")
    return ",".join(chain)


def ffmpeg_make_proxy(
    src: Path,
    dst: Path,
    info: MediaInfo,
    cfg: IngestConfig,
    focus_x: float = 0.5,
) -> None:
    """把原始素材转成统一的竖屏代理文件。

    代理文件固定为 cfg.width × cfg.height、cfg.fps、H.264、SDR、AAC 立体声。
    源文件没有音轨时补一条静音轨，这样后面 render 可以无条件按音视频一起拼接。

    参数：
        src:     原始文件
        dst:     代理文件输出路径
        info:    ffmpeg_probe 的结果
        cfg:     ingest 配置
        focus_x: 横屏裁切时的主体横向位置
    返回：无
    抛出：FFmpegError
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    vf = _vertical_filter(info, cfg, focus_x)

    cmd = ["ffmpeg", "-y", "-v", "error", "-nostdin"]
    # -noautorotate 之后由滤镜自己处理，避免旋转被应用两次
    cmd += ["-i", str(src)]
    if not info.has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]

    cmd += ["-vf", vf]
    cmd += ["-map", "0:v:0"]
    cmd += ["-map", "1:a:0" if not info.has_audio else "0:a:0"]
    cmd += [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", str(cfg.proxy_crf),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
        "-shortest",
        "-movflags", "+faststart",
        str(dst),
    ]
    _run(cmd, cfg.transcode_timeout, f"转码代理文件 {src.name}")


def ffmpeg_extract_frame(
    src: Path,
    time_s: float,
    dst: Path,
    short_side: int,
    timeout: int = 60,
) -> None:
    """抽一帧并缩到指定短边，存成 JPEG。

    参数：
        src:        代理文件
        time_s:     时间戳（秒）
        dst:        输出图片路径
        short_side: 缩放后的短边像素数，控制上传体积
        timeout:    超时秒数
    返回：无
    抛出：FFmpegError
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-nostdin",
        # -ss 放在 -i 前是关键帧级快速定位，抽缩略图足够准
        "-ss", f"{max(time_s, 0.0):.3f}",
        "-i", str(src),
        "-frames:v", "1",
        "-vf", f"scale={short_side}:-2:flags=lanczos",
        "-q:v", "4",
        str(dst),
    ]
    _run(cmd, timeout, f"抽帧 {src.name}@{time_s:.2f}s")


def _escape_filter_path(path: Path) -> str:
    """转义滤镜参数里的路径：冒号和反斜杠在 filtergraph 里有特殊含义。"""
    text = str(path)
    text = text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    return text


def _build_render_graph(
    edl: Edl,
    proxy_of_shot: dict[str, Path],
    cfg: RenderConfig,
) -> tuple[list[str], str, str, str]:
    """把 EDL 折成一条 filtergraph。

    做法是从第一个 cut 开始向后折叠：硬切用 concat，交叉淡化用 xfade + acrossfade，
    每并一个 cut 就更新累计时长，xfade 的 offset 依赖这个累计值。

    同一个代理文件只作为一个输入打开；被多个 cut 用到时显式插 split / asplit
    再分给各个 trim —— filtergraph 里一个输出 pad 只能接一个输入 pad，
    不显式分流的话多个 trim 共用 [0:v] 会接不上。

    参数：
        edl:           剪辑决策表
        proxy_of_shot: shot_id → 代理文件路径
        cfg:           render 配置
    返回：(输入文件参数列表, filtergraph 字符串, 视频输出标签, 音频输出标签)
    抛出：FFmpegError（EDL 引用了不存在的镜头，或没有任何 cut）

    cut 的 in / out 是相对代理文件开头的绝对时间，直接用作 trim 的参数。
    """
    # 第一遍：定输入编号，数每个输入被用到几次
    inputs: list[Path] = []
    input_index: dict[Path, int] = {}
    # (输入编号, in, out, 是否段首, 该段的转场)
    plan: list[tuple[int, float, float, bool, Transition]] = []

    for seg in edl.segments:
        for pos, cut in enumerate(seg.cuts):
            proxy = proxy_of_shot.get(cut.shot_id)
            if proxy is None:
                raise FFmpegError(f"EDL 里的镜头 «{cut.shot_id}» 在 analysis.json 里找不到")
            if proxy not in input_index:
                input_index[proxy] = len(inputs)
                inputs.append(proxy)
            plan.append((input_index[proxy], cut.in_, cut.out_, pos == 0, seg.transition))

    if not plan:
        raise FFmpegError("EDL 里没有任何 cut")

    uses: dict[int, int] = {}
    for idx, *_ in plan:
        uses[idx] = uses.get(idx, 0) + 1

    parts: list[str] = []

    # 第二遍：被复用的输入先分流成 n 条，每条给一个 trim 用
    branches: dict[int, list[tuple[str, str]]] = {}
    for idx, count in uses.items():
        if count == 1:
            branches[idx] = [(f"{idx}:v", f"{idx}:a")]
            continue
        v_labels = [f"sv{idx}_{k}" for k in range(count)]
        a_labels = [f"sa{idx}_{k}" for k in range(count)]
        parts.append(f"[{idx}:v]split={count}" + "".join(f"[{v}]" for v in v_labels))
        parts.append(f"[{idx}:a]asplit={count}" + "".join(f"[{a}]" for a in a_labels))
        branches[idx] = list(zip(v_labels, a_labels, strict=True))

    taken: dict[int, int] = {}
    # (时长, 是否段首, 该段转场, 视频标签, 音频标签)
    items: list[tuple[float, bool, Transition, str, str]] = []

    for n, (idx, t_in, t_out, is_seg_head, transition) in enumerate(plan):
        k = taken.get(idx, 0)
        taken[idx] = k + 1
        src_v, src_a = branches[idx][k]

        vlabel, alabel = f"v{n}", f"a{n}"
        parts.append(
            f"[{src_v}]trim=start={t_in:.3f}:end={t_out:.3f},"
            f"setpts=PTS-STARTPTS,format=yuv420p[{vlabel}]"
        )
        parts.append(
            f"[{src_a}]atrim=start={t_in:.3f}:end={t_out:.3f},"
            f"asetpts=PTS-STARTPTS[{alabel}]"
        )
        items.append((t_out - t_in, is_seg_head, transition, vlabel, alabel))

    # 第三遍：向后折叠
    _, _, _, cur_v, cur_a = items[0]
    total = items[0][0]
    for i, (dur, is_seg_head, transition, nxt_v, nxt_a) in enumerate(items[1:], start=1):
        out_v, out_a = f"xv{i}", f"xa{i}"
        use_xfade = is_seg_head and transition is Transition.XFADE
        # 交叉淡化要吃掉两边各半段，太短的 cut 退回硬切，避免 xfade 吃掉整段
        if use_xfade and min(total, dur) > cfg.xfade_duration * 1.5:
            d = cfg.xfade_duration
            offset = max(total - d, 0.0)
            parts.append(
                f"[{cur_v}][{nxt_v}]xfade=transition=fade:duration={d:.3f}:"
                f"offset={offset:.3f}[{out_v}]"
            )
            parts.append(f"[{cur_a}][{nxt_a}]acrossfade=d={d:.3f}[{out_a}]")
            total = total + dur - d
        else:
            parts.append(
                f"[{cur_v}][{cur_a}][{nxt_v}][{nxt_a}]concat=n=2:v=1:a=1[{out_v}][{out_a}]"
            )
            total += dur
        cur_v, cur_a = out_v, out_a

    input_args: list[str] = []
    for path in inputs:
        input_args += ["-i", str(path)]
    return input_args, ";".join(parts), cur_v, cur_a


def ffmpeg_render_edl(
    edl: Edl,
    proxy_of_shot: dict[str, Path],
    dst: Path,
    cfg: RenderConfig,
    ass_path: Path | None = None,
    height: int | None = None,
    voice_paths: list[Path] | None = None,
    ambient_duck: float = -12.0,
) -> None:
    """按 EDL 裁剪、拼接、可选烧字幕，一次 FFmpeg 调用出片。

    参数：
        edl:           剪辑决策表
        proxy_of_shot: shot_id → 代理文件路径
        dst:           输出视频
        cfg:           render 配置
        ass_path:      要烧进画面的 ASS 字幕；None 时不烧（调用方按 cfg.subtitles 决定传不传）
        height:        输出高度；给了就额外缩放（低清预览用）
        voice_paths:   按段落顺序排好的配音文件；给了就拼成配音轨盖在原声上。
                       调用方必须保证每段画面时长 == 该段配音时长（voice 模块负责），
                       所以这里直接顺序拼接，不做对齐
        ambient_duck:  有配音时把原片环境声再压低多少 dB
    返回：无
    抛出：FFmpegError
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    input_args, graph, vlabel, alabel = _build_render_graph(edl, proxy_of_shot, cfg)

    voice_files = [p for p in (voice_paths or []) if p.is_file()]
    voice_base = len(input_args) // 2  # 配音输入排在所有代理文件之后
    for path in voice_files:
        input_args += ["-i", str(path)]

    tail: list[str] = []
    cur_v = vlabel

    # 样式已经写在 ASS 文件里，所以滤镜参数只有一个路径，不需要 force_style。
    # force_style 的值里有逗号，新版 filtergraph 解析器会把它当成滤镜分隔符。
    if ass_path is not None and ass_path.is_file():
        if not ffmpeg_has_filter("ass"):
            raise FFmpegError(
                "这份 ffmpeg 没编 ass 滤镜（缺 libass），烧不了字幕。"
                "可以用 --subs none 出片，script.srt 照常生成。"
            )
        tail.append(f"[{cur_v}]ass='{_escape_filter_path(ass_path)}'[sv]")
        cur_v = "sv"

    if height is not None:
        tail.append(f"[{cur_v}]scale=-2:{height}:flags=lanczos[pv]")
        cur_v = "pv"

    cur_a = alabel
    if cfg.audio == "mute":
        tail.append(f"[{cur_a}]volume=0[ma]")
        cur_a = "ma"
    else:
        # 单遍 loudnorm 是近似值，粗剪够用；目的是把环境声压低给配音留空间
        tail.append(f"[{cur_a}]loudnorm=I={cfg.audio_lufs:.1f}:TP=-2.0:LRA=11[la]")
        cur_a = "la"

    if voice_files:
        # 配音轨：按段落顺序拼接。每段画面已经和它的配音等长，所以不用补静音
        for i in range(len(voice_files)):
            tail.append(
                f"[{voice_base + i}:a]aresample=48000,aformat=channel_layouts=stereo[vo{i}]"
            )
        joined = "".join(f"[vo{i}]" for i in range(len(voice_files)))
        if len(voice_files) > 1:
            tail.append(f"{joined}concat=n={len(voice_files)}:v=0:a=1[voice]")
        else:
            tail.append(f"{joined}anull[voice]")
        # 环境声再压一档给人声让路；normalize=0 避免 amix 把总音量砍半
        tail.append(f"[{cur_a}]volume={ambient_duck:.1f}dB[duck]")
        tail.append("[duck][voice]amix=inputs=2:duration=longest:normalize=0[mixed]")
        cur_a = "mixed"

    full_graph = ";".join([graph, *tail]) if tail else graph

    cmd = ["ffmpeg", "-y", "-v", "error", "-nostdin", *input_args]
    cmd += ["-filter_complex", full_graph]
    cmd += ["-map", f"[{cur_v}]", "-map", f"[{cur_a}]"]
    cmd += [
        "-c:v", "libx264",
        "-preset", cfg.preset,
        "-crf", str(cfg.crf),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart",
        str(dst),
    ]
    _run(cmd, cfg.render_timeout, f"出片 {dst.name}")


def ffmpeg_detect_silence(
    path: Path,
    noise_db: float = -30.0,
    min_silence: float = 0.25,
    timeout: int = 300,
) -> list[tuple[float, float]]:
    """找出音频里的静音段。

    用来把整条配音轨按停顿切成一句一句——剪映之类的工具只能整条导出，
    而里面每句话的实际长度和我们给的字幕时间码对不上，只能靠停顿找边界。

    参数：
        path:        音频或视频文件
        noise_db:    低于这个响度算静音（dBFS，越接近 0 越严格）
        min_silence: 至少这么长才算一段停顿（秒）
        timeout:     超时秒数
    返回：[(静音起点, 静音终点), ...]，按时间排序
    抛出：FFmpegError
    """
    cmd = [
        "ffmpeg", "-v", "info", "-nostdin",
        "-i", str(path),
        "-af", f"silencedetect=noise={noise_db}dB:d={min_silence}",
        "-f", "null", "-",
    ]
    # silencedetect 把结果打在 stderr 上，而且退出码是 0
    proc = _run(cmd, timeout, f"检测静音 {path.name}")

    spans: list[tuple[float, float]] = []
    start: float | None = None
    for line in proc.stderr.splitlines():
        if "silence_start:" in line:
            try:
                start = float(line.split("silence_start:")[1].split()[0])
            except (IndexError, ValueError):
                start = None
        elif "silence_end:" in line and start is not None:
            try:
                end = float(line.split("silence_end:")[1].split()[0])
            except (IndexError, ValueError):
                continue
            spans.append((start, end))
            start = None

    # 结尾的静音没有 silence_end，补上
    if start is not None:
        spans.append((start, ffmpeg_probe_duration(path, timeout)))
    return spans


def ffmpeg_cut_audio(
    src: Path,
    dst: Path,
    start: float,
    end: float,
    timeout: int = 120,
) -> None:
    """从音频里切出一段。

    参数：
        src:     源音频
        dst:     输出文件
        start:   起点（秒）
        end:     终点（秒）
        timeout: 超时秒数
    返回：无
    抛出：FFmpegError
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-nostdin",
        "-i", str(src),
        "-ss", f"{max(start, 0.0):.3f}",
        "-to", f"{end:.3f}",
        "-c:a", "aac", "-b:a", "192k",
        str(dst),
    ]
    _run(cmd, timeout, f"切配音 {dst.name}")


def ffmpeg_make_test_audio(
    dst: Path,
    duration: float,
    frequency: int = 440,
    timeout: int = 60,
) -> None:
    """生成一段测试音频，供配音回填的测试使用。

    参数：
        dst:       输出文件
        duration:  时长（秒）
        frequency: 正弦波频率，调不同值方便分辨是哪一段
        timeout:   超时秒数
    返回：无
    抛出：FFmpegError
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-nostdin",
        "-f", "lavfi",
        "-i", f"sine=frequency={frequency}:duration={duration}",
        "-c:a", "aac",
        str(dst),
    ]
    _run(cmd, timeout, f"生成测试音频 {dst.name}")


def ffmpeg_make_test_clip(
    dst: Path,
    duration: float,
    width: int,
    height: int,
    label: str,
    fps: int = 30,
    with_audio: bool = True,
    timeout: int = 120,
) -> None:
    """生成一段合成测试素材，供测试和 autocut demo 使用。

    参数：
        dst:        输出文件
        duration:   时长（秒）
        width/height: 分辨率
        label:      烧在画面上的文字，方便肉眼确认顺序
        fps:        帧率
        with_audio: 是否带音轨
        timeout:    超时秒数
    返回：无
    抛出：FFmpegError
    """
    dst.parent.mkdir(parents=True, exist_ok=True)

    # 画面上的编号只是方便肉眼分辨顺序。drawtext 不是所有 ffmpeg 都编进去
    # （Homebrew 的 9.1 就没有），而且探测滤镜列表本身也可能失败，
    # 所以带编号先试一次，不行就不画编号再来一次，别为这点装饰卡住素材生成。
    font = _find_drawtext_font()
    wants_label = bool(label) and font is not None and ffmpeg_has_filter("drawtext")

    for with_label in ([True, False] if wants_label else [False]):
        cmd = ["ffmpeg", "-y", "-v", "error", "-nostdin"]
        cmd += [
            "-f", "lavfi",
            "-i", f"testsrc2=size={width}x{height}:rate={fps}:duration={duration}",
        ]
        if with_audio:
            cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
        if with_label:
            cmd += [
                "-vf",
                f"drawtext=fontfile={font}:text='{label}':fontsize={max(height // 12, 24)}:"
                f"fontcolor=white:box=1:boxcolor=black@0.5:x=(w-text_w)/2:y=(h-text_h)/2",
            ]
        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
        if with_audio:
            cmd += ["-c:a", "aac", "-shortest"]
        cmd += [str(dst)]

        try:
            _run(cmd, timeout, f"生成测试素材 {dst.name}")
            return
        except FFmpegError:
            if not with_label:
                raise
