"""config 的加载、覆盖、校验。"""

from __future__ import annotations

from pathlib import Path

import pytest

from autocut.config import ConfigError, config_load, config_override


def test_repo_config_loads() -> None:
    cfg = config_load()
    assert cfg.run.mode in ("agent", "api")
    assert cfg.ingest.width == 1080
    assert cfg.ingest.height == 1920
    assert cfg.llm.default in ("gemini", "deepseek", "claude")


def test_project_config_overrides_repo(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        '[script]\ntarget_duration = 90\n[render]\nsubtitles = "none"\n',
        encoding="utf-8",
    )
    cfg = config_load(tmp_path)
    assert cfg.script.target_duration == 90
    assert cfg.render.subtitles == "none"
    # 没覆盖的项保持仓库默认
    assert cfg.ingest.fps == 30


def test_unknown_key_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("[render]\nnope = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="未知配置项"):
        config_load(tmp_path)


def test_bad_hdr_mode_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('[ingest]\nhdr = "guess"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="hdr"):
        config_load(tmp_path)


def test_hdr_skip_is_accepted(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('[ingest]\nhdr = "skip"\n', encoding="utf-8")
    assert config_load(tmp_path).ingest.hdr == "skip"


def test_bad_enum_value_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('[render]\nsubtitles = "glue"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="subtitles"):
        config_load(tmp_path)


def test_target_above_max_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        "[script]\ntarget_duration = 300\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="max_duration"):
        config_load(tmp_path)


def test_unknown_stage_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        '[llm.stages]\nrender = "claude"\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="analyze"):
        config_load(tmp_path)


def test_override_provider_clears_stage_mapping() -> None:
    cfg = config_load()
    out = config_override(cfg, provider="claude")
    assert out.llm.default == "claude"
    assert out.llm.provider_for("script") == "claude"


def test_override_ignores_none() -> None:
    cfg = config_load()
    out = config_override(cfg, provider=None, style=None, subtitles=None)
    assert out.llm.default == cfg.llm.default
    assert out.script.style == cfg.script.style


def test_stage_provider_falls_back_to_default() -> None:
    cfg = config_load()
    assert cfg.llm.provider_for("analyze") == cfg.llm.provider_for("plan")
