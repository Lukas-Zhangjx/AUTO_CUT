"""llm：API 模式下的模型调用。

每个 provider 一个文件，都实现 base.LlmProvider 的三个方法：
    describe_shots(task, prompt)        — 看图，返回每个镜头的语义字段
    write_script(context, prompt, style) — 写口播稿，返回 Script
    plan_edl(context, prompt, feedback)  — 排画面，返回 Edl

Agent 模式不会用到本包，所以 SDK 全部延迟 import，没装也不影响 CLI 启动。
"""

from __future__ import annotations

from ..config import Config, config_api_key
from .base import LlmError, LlmProvider

PROVIDER_NAMES = ("gemini", "deepseek", "claude")


def llm_get_provider(name: str, cfg: Config) -> LlmProvider:
    """按名称构造 provider。

    参数：
        name: gemini | deepseek | claude
        cfg:  全部配置
    返回：LlmProvider 实例
    抛出：LlmError（名称不认识）、ConfigError（没配 key）
    """
    if name not in PROVIDER_NAMES:
        raise LlmError(f"未知 provider «{name}»，可选：{', '.join(PROVIDER_NAMES)}")

    options = cfg.llm.options(name)
    api_key = config_api_key(name)

    if name == "gemini":
        from .gemini import GeminiProvider

        return GeminiProvider(api_key=api_key, options=options, llm_cfg=cfg.llm)
    if name == "deepseek":
        from .deepseek import DeepSeekProvider

        return DeepSeekProvider(api_key=api_key, options=options, llm_cfg=cfg.llm)

    from .claude import ClaudeProvider

    return ClaudeProvider(api_key=api_key, options=options, llm_cfg=cfg.llm)


__all__ = ["PROVIDER_NAMES", "LlmError", "LlmProvider", "llm_get_provider"]
