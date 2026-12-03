"""llm.claude：Claude provider（Anthropic SDK）。

用 tool use 做结构化输出：把 schema 作为唯一工具的 input_schema，
并用 tool_choice 强制调用，模型只能按 schema 填参数，拿不到自由文本。

依赖：llm.base、config。SDK 延迟 import。
"""

from __future__ import annotations

from typing import Any

from ..config import LlmConfig
from .base import ImagePart, LlmError, LlmProvider, LlmQuotaExhausted, LlmRateLimited, Usage

_TOOL_NAME = "emit_result"
_MAX_TOKENS = 8192


class ClaudeProvider(LlmProvider):
    """调用 Claude 的 provider。"""

    name = "claude"

    def __init__(self, api_key: str, options: dict[str, Any], llm_cfg: LlmConfig) -> None:
        super().__init__(api_key, options, llm_cfg)
        if not self._model:
            raise LlmError('config.toml 里 [llm.claude] 没写 model')
        self._client: Any = None

    def _ensure_client(self) -> Any:
        """延迟创建 SDK 客户端，没装 SDK 时给出安装命令。"""
        if self._client is not None:
            return self._client
        try:
            from anthropic import Anthropic
        except ImportError as exc:
            raise LlmError(
                "没装 Anthropic SDK。请运行：uv pip install 'autocut[claude]' "
                "（或 pip install anthropic）"
            ) from exc

        self._client = Anthropic(
            api_key=self._api_key,
            timeout=float(self._cfg.timeout),
            max_retries=0,  # 重试统一由基类管
        )
        return self._client

    def _complete_json(
        self,
        model: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        images: list[ImagePart],
    ) -> tuple[dict[str, Any], Usage]:
        """发一次 messages.create 并从 tool_use 块里取结果。"""
        client = self._ensure_client()

        content: list[dict[str, Any]] = []
        for img in images:
            if img.label:
                content.append({"type": "text", "text": f"[{img.label}]"})
            content.append(
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": img.mime, "data": img.b64()},
                }
            )
        content.append({"type": "text", "text": user})

        try:
            resp = client.messages.create(
                model=model,
                max_tokens=_MAX_TOKENS,
                system=system,
                messages=[{"role": "user", "content": content}],
                tools=[
                    {
                        "name": _TOOL_NAME,
                        "description": "按 schema 返回结果。只调用这个工具，不要输出自由文本。",
                        "input_schema": schema,
                    }
                ],
                tool_choice={"type": "tool", "name": _TOOL_NAME},
            )
        except Exception as exc:
            raise _classify(exc) from exc

        block = next(
            (b for b in resp.content if getattr(b, "type", "") == "tool_use"),
            None,
        )
        if block is None:
            raise LlmError("Claude 没有调用工具，拿不到结构化结果")
        data = getattr(block, "input", None)
        if not isinstance(data, dict):
            raise LlmError(f"工具参数不是对象：{type(data).__name__}")

        usage = Usage(
            model=model,
            input_tokens=int(getattr(resp.usage, "input_tokens", 0) or 0),
            output_tokens=int(getattr(resp.usage, "output_tokens", 0) or 0),
        )
        return data, usage


def _classify(exc: Exception) -> LlmError:
    """把 SDK 异常翻成项目自己的异常类型。"""
    message = str(exc)
    status = getattr(exc, "status_code", None)
    lowered = message.lower()

    if "credit balance" in lowered or "billing" in lowered:
        return LlmQuotaExhausted(
            f"Anthropic 额度不足：{message}\n充值后再试，或改用其他 provider。"
        )
    if status == 429 or "rate_limit" in lowered:
        retry_after = None
        headers = getattr(getattr(exc, "response", None), "headers", None)
        if headers is not None:
            raw = headers.get("retry-after")
            if raw:
                try:
                    retry_after = float(raw)
                except ValueError:
                    retry_after = None
        return LlmRateLimited(f"Claude 限流：{message}", retry_after=retry_after)
    return LlmError(f"Claude 调用出错：{message}")
