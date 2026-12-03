"""llm.gemini：Gemini provider（API 模式默认）。

用 google-genai SDK 的 response_schema 做结构化输出。
免费档有 RPM 限制，基类会按 config.toml 里的 max_rpm 主动限速；
限流或额度用完时降级到 fallback_model。

注意：Gemini 免费档的数据可能被 Google 用于改进产品，免费额度也可能调整。

依赖：llm.base、config。SDK 延迟 import。
"""

from __future__ import annotations

import json
from typing import Any

from ..config import LlmConfig
from .base import ImagePart, LlmError, LlmProvider, LlmQuotaExhausted, LlmRateLimited, Usage


class GeminiProvider(LlmProvider):
    """调用 Gemini 的 provider。"""

    name = "gemini"

    def __init__(self, api_key: str, options: dict[str, Any], llm_cfg: LlmConfig) -> None:
        super().__init__(api_key, options, llm_cfg)
        if not self._model:
            raise LlmError('config.toml 里 [llm.gemini] 没写 model')
        self._client: Any = None

    def _ensure_client(self) -> Any:
        """延迟创建 SDK 客户端，没装 SDK 时给出安装命令。"""
        if self._client is not None:
            return self._client
        try:
            from google import genai
        except ImportError as exc:
            raise LlmError(
                "没装 Gemini SDK。请运行：uv pip install 'autocut[gemini]' "
                "（或 pip install google-genai）"
            ) from exc

        self._client = genai.Client(api_key=self._api_key)
        return self._client

    def _complete_json(
        self,
        model: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        images: list[ImagePart],
    ) -> tuple[dict[str, Any], Usage]:
        """发一次 generate_content 并返回 (dict, Usage)。"""
        client = self._ensure_client()
        from google.genai import types

        parts: list[Any] = [types.Part.from_text(text=user)]
        for img in images:
            if img.label:
                parts.append(types.Part.from_text(text=f"[{img.label}]"))
            parts.append(types.Part.from_bytes(data=img.data, mime_type=img.mime))

        config = types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_schema=schema,
            # SDK 的超时单位是毫秒
            http_options=types.HttpOptions(timeout=self._cfg.timeout * 1000),
        )

        try:
            resp = client.models.generate_content(
                model=model,
                contents=[types.Content(role="user", parts=parts)],
                config=config,
            )
        except Exception as exc:
            raise _classify(exc) from exc

        text = getattr(resp, "text", None)
        if not text:
            raise LlmError("Gemini 返回为空，可能被安全策略拦下")

        meta = getattr(resp, "usage_metadata", None)
        usage = Usage(
            model=model,
            input_tokens=int(getattr(meta, "prompt_token_count", 0) or 0),
            output_tokens=int(getattr(meta, "candidates_token_count", 0) or 0),
        )
        return self._parse_json(text), usage


def _classify(exc: Exception) -> LlmError:
    """把 SDK 异常翻成项目自己的异常类型，便于基类决定重试还是降级。"""
    message = str(exc)
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    lowered = message.lower()

    if "resource_exhausted" in lowered or "quota" in lowered:
        return LlmQuotaExhausted(
            f"Gemini 免费额度用完或配额不足：{message}\n"
            f"可以等配额重置，或改用其他 provider：autocut run <项目> --provider deepseek"
        )
    if code == 429 or "429" in message or "rate limit" in lowered:
        return LlmRateLimited(f"Gemini 限流：{message}", retry_after=_retry_after(message))
    return LlmError(f"Gemini 调用出错：{message}")


def _retry_after(message: str) -> float | None:
    """从错误消息里尽量抠出服务端建议的等待秒数。"""
    try:
        data = json.loads(message[message.index("{") :])
    except (ValueError, json.JSONDecodeError):
        return None
    details = data.get("error", {}).get("details", [])
    for item in details if isinstance(details, list) else []:
        delay = item.get("retryDelay") if isinstance(item, dict) else None
        if isinstance(delay, str) and delay.endswith("s"):
            try:
                return float(delay[:-1])
            except ValueError:
                return None
    return None
