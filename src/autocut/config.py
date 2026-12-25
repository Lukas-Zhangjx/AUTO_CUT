"""配置加载：仓库根目录的 config.toml + 项目内同名文件覆盖 + 命令行覆盖。

读取顺序（后者覆盖前者）：
    1. 本模块内置默认值
    2. 仓库根目录 config.toml
    3. 项目文件夹内 config.toml（可选）
    4. 命令行参数

同时负责从 .env / 系统环境变量读取 API key。代码里不出现任何 key。

依赖：无 autocut 模块（paths 反过来依赖本模块的 projects_dir）。
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# 仓库根目录：src/autocut/config.py → 上三级
REPO_ROOT = Path(__file__).resolve().parents[2]

# provider 名 → 环境变量名
PROVIDER_ENV_KEYS = {
    "gemini": "GEMINI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "claude": "ANTHROPIC_API_KEY",
}


class ConfigError(ValueError):
    """配置文件写错时抛出。"""


@dataclass(frozen=True)
class RunConfig:
    mode: str = "agent"              # agent | api
    projects_dir: str = "./projects"


@dataclass(frozen=True)
class IngestConfig:
    width: int = 1080
    height: int = 1920
    fps: int = 30
    proxy_crf: int = 23
    probe_timeout: int = 60
    transcode_timeout: int = 900
    hdr: str = "tonemap"  # tonemap = 转成 SDR（要 ffmpeg 带 libzimg）| skip = 不转，颜色会发灰


@dataclass(frozen=True)
class AnalyzeConfig:
    scene_threshold: float = 27.0
    min_shot_len: float = 1.0
    frames_per_shot: int = 3
    agent_frames_per_shot: int = 2
    frame_short_side: int = 768
    blur_threshold: float = 0.15
    shake_threshold: float = 0.25


@dataclass(frozen=True)
class ScriptConfig:
    target_duration: int = 60
    max_duration: int = 120
    chars_per_sec: float = 4.0
    style: str = "default"
    opening_template: str = "德国留子{topic} vlog"


@dataclass(frozen=True)
class PlanConfig:
    min_cut: float = 1.0
    max_cut: float = 6.0
    seg_tolerance: float = 0.3
    reuse_shots: bool = False
    max_retries: int = 2


@dataclass(frozen=True)
class ReviewConfig:
    preview_height: int = 960
    redrift_threshold: float = 0.5


@dataclass(frozen=True)
class VoiceConfig:
    """配音回填：按真实音频时长重排画面。"""

    ambient_duck: float = -12.0   # 有配音时环境声再压低多少 dB
    max_stretch: float = 2.5      # 单段画面相对原时长最多伸缩几倍，超了就报出来
    probe_timeout: int = 60
    # 整条音轨切分：剪映只能整条导出，按停顿还原成一段一段
    silence_db: float = -30.0     # 低于这个响度算静音；切少了就调高
    silence_min: float = 0.25     # 至少这么长才算停顿（秒）；切多了就调大
    split_pad: float = 0.05       # 每段前后各留一点，别把字头字尾切掉


@dataclass(frozen=True)
class RenderConfig:
    subtitles: str = "burn"          # burn | none
    transition: str = "cut"          # cut | xfade
    xfade_duration: float = 0.2
    crf: int = 20
    preset: str = "veryfast"
    audio: str = "ambient"           # ambient | mute
    audio_lufs: float = -25.0
    render_timeout: int = 1800
    subtitle_font_size: int = 64   # 像素，以 1080×1920 为参照
    subtitle_margin_v: int = 220


@dataclass(frozen=True)
class LlmConfig:
    default: str = "gemini"
    timeout: int = 120
    max_retries: int = 3
    stages: dict[str, str] = field(default_factory=dict)
    providers: dict[str, dict[str, Any]] = field(default_factory=dict)

    def provider_for(self, stage: str) -> str:
        """某个步骤该用哪个 provider。

        参数：
            stage: analyze | script | plan
        返回：provider 名
        """
        return self.stages.get(stage, self.default)

    def options(self, provider: str) -> dict[str, Any]:
        """取某个 provider 的参数块（model、base_url 等），不存在时返回空 dict。"""
        return dict(self.providers.get(provider, {}))


@dataclass(frozen=True)
class Config:
    """全部配置。各流水线模块只读自己那一块。"""

    run: RunConfig = field(default_factory=RunConfig)
    ingest: IngestConfig = field(default_factory=IngestConfig)
    analyze: AnalyzeConfig = field(default_factory=AnalyzeConfig)
    script: ScriptConfig = field(default_factory=ScriptConfig)
    plan: PlanConfig = field(default_factory=PlanConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    render: RenderConfig = field(default_factory=RenderConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)


_SECTION_TYPES = {
    "run": RunConfig,
    "ingest": IngestConfig,
    "analyze": AnalyzeConfig,
    "script": ScriptConfig,
    "plan": PlanConfig,
    "review": ReviewConfig,
    "render": RenderConfig,
    "voice": VoiceConfig,
}


def _read_toml(path: Path) -> dict[str, Any]:
    """读一个 TOML 文件，不存在时返回空 dict。"""
    if not path.is_file():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并两层 TOML 字典，override 里的值优先。"""
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _build_section(name: str, raw: dict[str, Any]) -> Any:
    """用 TOML 里的值构造某一节的 dataclass，未知字段直接报错。"""
    cls = _SECTION_TYPES[name]
    known = {f.name for f in cls.__dataclass_fields__.values()}
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"config.toml [{name}] 有未知配置项：{', '.join(sorted(unknown))}")
    return cls(**raw)


def _build_llm(raw: dict[str, Any]) -> LlmConfig:
    """[llm] 节结构比别的节复杂：stages 是子表，其余子表都是 provider 参数。"""
    scalars = {k: v for k, v in raw.items() if not isinstance(v, dict)}
    known = {"default", "timeout", "max_retries"}
    unknown = set(scalars) - known
    if unknown:
        raise ConfigError(f"config.toml [llm] 有未知配置项：{', '.join(sorted(unknown))}")

    stages = {k: str(v) for k, v in raw.get("stages", {}).items()}
    providers = {k: v for k, v in raw.items() if isinstance(v, dict) and k != "stages"}
    return LlmConfig(stages=stages, providers=providers, **scalars)


def config_load(project_root: Path | None = None) -> Config:
    """加载配置。

    参数：
        project_root: 项目文件夹；给了就再叠加项目内的 config.toml
    返回：Config
    抛出：ConfigError（配置项不认识）
    """
    raw = _read_toml(REPO_ROOT / "config.toml")
    if project_root is not None:
        raw = _merge(raw, _read_toml(project_root / "config.toml"))

    sections: dict[str, Any] = {}
    for name in _SECTION_TYPES:
        sections[name] = _build_section(name, raw.get(name, {}))
    sections["llm"] = _build_llm(raw.get("llm", {}))

    cfg = Config(**sections)
    _validate(cfg)
    return cfg


def _validate(cfg: Config) -> None:
    """检查取值范围，早报错好过在 FFmpeg 阶段炸。"""
    if cfg.run.mode not in ("agent", "api"):
        raise ConfigError(f'[run] mode 只能是 "agent" 或 "api"，当前是 "{cfg.run.mode}"')
    if cfg.ingest.hdr not in ("tonemap", "skip"):
        raise ConfigError(f'[ingest] hdr 只能是 "tonemap" 或 "skip"，当前是 "{cfg.ingest.hdr}"')
    if cfg.render.subtitles not in ("burn", "none"):
        raise ConfigError(f'[render] subtitles 只能是 "burn" 或 "none"，当前是 "{cfg.render.subtitles}"')
    if cfg.render.transition not in ("cut", "xfade"):
        raise ConfigError(f'[render] transition 只能是 "cut" 或 "xfade"，当前是 "{cfg.render.transition}"')
    if cfg.render.audio not in ("ambient", "mute"):
        raise ConfigError(f'[render] audio 只能是 "ambient" 或 "mute"，当前是 "{cfg.render.audio}"')
    if cfg.script.target_duration > cfg.script.max_duration:
        raise ConfigError(
            f"[script] target_duration({cfg.script.target_duration}) "
            f"不能超过 max_duration({cfg.script.max_duration})"
        )
    if cfg.plan.min_cut >= cfg.plan.max_cut:
        raise ConfigError(f"[plan] min_cut({cfg.plan.min_cut}) 必须小于 max_cut({cfg.plan.max_cut})")
    unknown_stages = set(cfg.llm.stages) - {"analyze", "script", "plan"}
    if unknown_stages:
        raise ConfigError(
            f"[llm.stages] 只认识 analyze / script / plan，多了：{', '.join(sorted(unknown_stages))}"
        )


def config_override(cfg: Config, **overrides: Any) -> Config:
    """用命令行参数覆盖配置，None 值忽略。

    参数：
        cfg:       已加载的配置
        overrides: provider / style / target_duration / subtitles / mode 等
    返回：新的 Config（dataclass 不可变，返回副本）
    """
    run, script_c, render_c, llm = cfg.run, cfg.script, cfg.render, cfg.llm

    if overrides.get("mode") is not None:
        run = replace(run, mode=overrides["mode"])
    if overrides.get("provider") is not None:
        llm = replace(llm, default=overrides["provider"], stages={})
    if overrides.get("style") is not None:
        script_c = replace(script_c, style=overrides["style"])
    if overrides.get("target_duration") is not None:
        script_c = replace(script_c, target_duration=int(overrides["target_duration"]))
    if overrides.get("subtitles") is not None:
        render_c = replace(render_c, subtitles=overrides["subtitles"])

    new = Config(
        run=run,
        ingest=cfg.ingest,
        analyze=cfg.analyze,
        script=script_c,
        plan=cfg.plan,
        review=cfg.review,
        render=render_c,
        voice=cfg.voice,
        llm=llm,
    )
    _validate(new)
    return new


def config_api_key(provider: str) -> str:
    """读取某个 provider 的 API key。

    先加载 .env（不覆盖已存在的系统环境变量），再读对应环境变量。

    参数：
        provider: gemini | deepseek | claude
    返回：key 字符串
    抛出：ConfigError（provider 不认识，或 key 没配置，消息里说明配在哪）
    """
    load_dotenv(REPO_ROOT / ".env", override=False)

    env_name = PROVIDER_ENV_KEYS.get(provider)
    if env_name is None:
        raise ConfigError(f"未知 provider «{provider}»，可选：{', '.join(PROVIDER_ENV_KEYS)}")

    key = os.environ.get(env_name, "").strip()
    if not key:
        raise ConfigError(
            f"没找到 {provider} 的 API key。请在 {REPO_ROOT / '.env'} 里填 {env_name}=...，"
            f"或导出同名环境变量；也可以改用 Agent 模式（config.toml 里 mode = \"agent\"）。"
        )
    return key
