"""llm.deepseek：DeepSeek provider（OpenAI 兼容接口）。

DeepSeek 的 JSON mode 不接受 schema，所以把 schema 作为文字附在 system prompt 后面，
返回后仍然用 Pydantic 校验，校验不过会被基类当成一次失败并重试。

依赖：llm.base、config。SDK 延迟 import。
"""

from __future__ import annotations

import json
from typing import Any

from ..config import LlmConfig
from .base import ImagePart, LlmError, LlmProvider, LlmQuotaExhausted, LlmRateLimited, Usage

_DEFAULT_BASE_URL = "https://api.deepseek.com"


class DeepSeekProvider(LlmProvider):
    """调用 DeepSeek 的 provider。"""

    name = "deepseek"

    def __init__(self, api_key: str, options: dict[str, Any], llm_cfg: LlmConfig) -> None:
        super().__init__(api_key, options, llm_cfg)
        if not self._model:
            raise LlmError('config.toml 里 [llm.deepseek] 没写 model')
        self._base_url = str(options.get("base_url") or _DEFAULT_BASE_URL)
        self._client: Any = None

    def _ensure_client(self) -> Any:
        """延迟创建 SDK 客户端，没装 SDK 时给出安装命令。"""
        if self._client is not None:
            return self._client
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise LlmError(
                "没装 OpenAI 兼容 SDK。请运行：uv pip install 'autocut[deepseek]' "
                "（或 pip install openai）"
            ) from exc

        self._client = OpenAI(
            api_key=self._api_key,
            base_url=self._base_url,
            timeout=float(self._cfg.timeout),
            max_retries=0,  # 重试统一由基类管，避免两层重试叠加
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
        """发一次 chat.completions 并返回 (dict, Usage)。"""
        client = self._ensure_client()

        content: list[dict[str, Any]] = [{"type": "text", "text": user}]
        for img in images:
            if img.label:
                content.append({"type": "text", "text": f"[{img.label}]"})
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{img.mime};base64,{img.b64()}"},
                }
            )

        system_with_schema = (
            f"{system}\n\n# 输出格式\n\n严格按下面的 JSON Schema 输出，不要加任何解释文字：\n"
            f"```json\n{json.dumps(schema, ensure_ascii=False, indent=2)}\n```"
        )

        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_with_schema},
                    {"role": "user", "content": content},
                ],
                response_format={"type": "json_object"},
            )
        except Exception as exc:
            raise _classify(exc) from exc

        if not resp.choices:
            raise LlmError("DeepSeek 返回里没有 choices")
        text = resp.choices[0].message.content or ""

        usage = Usage(
            model=model,
            input_tokens=int(getattr(resp.usage, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(resp.usage, "completion_tokens", 0) or 0),
        )
        return self._parse_json(text), usage


def _classify(exc: Exception) -> LlmError:
    """把 SDK 异常翻成项目自己的异常类型。"""
    message = str(exc)
    status = getattr(exc, "status_code", None)
    lowered = message.lower()

    if status == 402 or "insufficient balance" in lowered:
        return LlmQuotaExhausted(
            f"DeepSeek 余额不足：{message}\n充值后再试，或改用其他 provider。"
        )
    if status == 429 or "rate limit" in lowered:
        retry_after = None
        headers = getattr(getattr(exc, "response", None), "headers", None)
        if headers is not None:
            raw = headers.get("retry-after")
            if raw:
                try:
                    retry_after = float(raw)
                except ValueError:
                    retry_after = None
        return LlmRateLimited(f"DeepSeek 限流：{message}", retry_after=retry_after)
    return LlmError(f"DeepSeek 调用出错：{message}")
