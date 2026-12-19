"""llm.base：provider 的统一接口，以及重试、限速、结构化输出的公共逻辑。

三类调用都用结构化输出定义 schema（Claude 用 tool use，Gemini 用 response_schema，
DeepSeek 用 JSON mode + schema 说明），不靠"请输出 JSON"这类文字约束。

schema 在本模块里手写成扁平形式，而不是直接用 Pydantic 的 model_json_schema()：
Pydantic 会生成 $ref / $defs，部分服务端不接受，而且 AI 只需要填语义字段，
客观字段（时间、质量分）以本地结果为准。

依赖：config、models。不依赖任何流水线模块。
"""

from __future__ import annotations

import base64
import json
import random
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import LlmConfig
from ..models import Edl, Script, ShotRole

_ROLE_VALUES = [r.value for r in ShotRole]


class LlmError(RuntimeError):
    """模型调用失败，消息面向用户。"""


class LlmRateLimited(LlmError):
    """被限流，retry_after 是服务端建议的等待秒数。"""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LlmQuotaExhausted(LlmError):
    """免费额度用完，提示切换 provider，不静默失败。"""


@dataclass(frozen=True)
class Usage:
    """一次调用的 token 用量。"""

    model: str
    input_tokens: int
    output_tokens: int

    def total(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class ImagePart:
    """一张要上传的图片。"""

    data: bytes
    mime: str = "image/jpeg"
    label: str = ""

    @classmethod
    def from_path(cls, path: Path, label: str = "") -> ImagePart:
        """从文件读图片。

        抛出：LlmError（文件不存在）
        """
        if not path.is_file():
            raise LlmError(f"帧图不存在：{path}")
        return cls(data=path.read_bytes(), label=label)

    def b64(self) -> str:
        """base64 编码，给需要 data URI 的 SDK 用。"""
        return base64.b64encode(self.data).decode("ascii")


# --------------------------------------------------------------------------
# 结构化输出的 schema
# --------------------------------------------------------------------------

SEMANTICS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "shots": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "shot_id": {"type": "string"},
                    "summary": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "role": {
                        "type": "array",
                        "items": {"type": "string", "enum": _ROLE_VALUES},
                    },
                    "usable": {
                        "type": "array",
                        "items": {
                            "type": "array",
                            "items": {"type": "number"},
                        },
                    },
                    "focus_x": {"type": "number"},
                },
                "required": ["shot_id", "summary", "tags", "role", "usable", "focus_x"],
            },
        }
    },
    "required": ["shots"],
}

SCRIPT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "style": {"type": "string"},
        "chars_per_sec": {"type": "number"},
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "seg_id": {"type": "integer"},
                    "text": {"type": "string"},
                    "est_duration": {"type": "number"},
                    "visual_hint": {"type": "string"},
                    "shot_id": {"type": "string"},
                },
                "required": ["seg_id", "text", "est_duration", "visual_hint", "shot_id"],
            },
        },
    },
    "required": ["title", "style", "chars_per_sec", "segments"],
}

EDL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "version": {"type": "integer"},
        "target_duration": {"type": "number"},
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "seg_id": {"type": "integer"},
                    "cuts": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "shot_id": {"type": "string"},
                                "in": {"type": "number"},
                                "out": {"type": "number"},
                            },
                            "required": ["shot_id", "in", "out"],
                        },
                    },
                    "transition": {"type": "string", "enum": ["cut", "xfade"]},
                    "reason": {"type": "string"},
                },
                "required": ["seg_id", "cuts", "transition", "reason"],
            },
        },
    },
    "required": ["version", "target_duration", "segments"],
}


# --------------------------------------------------------------------------
# provider 基类
# --------------------------------------------------------------------------


class LlmProvider(ABC):
    """所有 provider 的基类。

    子类只需要实现 _complete_json：收 system / user / schema / images，
    返回 (解析好的 dict, Usage)。重试、限速、落用量日志都在基类里做。
    """

    name: str = "base"

    def __init__(self, api_key: str, options: dict[str, Any], llm_cfg: LlmConfig) -> None:
        """参数：
            api_key: 该 provider 的 key
            options: config.toml 里 [llm.<name>] 的内容
            llm_cfg: [llm] 节，取 timeout 和 max_retries
        """
        self._api_key = api_key
        self._options = dict(options)
        self._cfg = llm_cfg
        self._model = str(options.get("model") or "")
        self._fallback_model = options.get("fallback_model")
        self._max_rpm = int(options.get("max_rpm") or 0)
        self._last_call_at = 0.0
        self._usage: list[Usage] = []

    # ---- 子类实现 ----

    @abstractmethod
    def _complete_json(
        self,
        model: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        images: list[ImagePart],
    ) -> tuple[dict[str, Any], Usage]:
        """发一次请求并拿回 JSON 结果。

        实现者负责：带上 self._cfg.timeout 超时、把 429 转成 LlmRateLimited、
        把额度用尽转成 LlmQuotaExhausted。
        """

    # ---- 公共能力 ----

    @property
    def model(self) -> str:
        """当前使用的主模型名，用于拼缓存 key。"""
        return self._model

    def usage_records(self) -> list[Usage]:
        """返回本次运行累计的用量记录。"""
        return list(self._usage)

    def _throttle(self) -> None:
        """按 max_rpm 主动限速，避免一上来就被服务端 429。"""
        if self._max_rpm <= 0:
            return
        min_gap = 60.0 / self._max_rpm
        waited = time.monotonic() - self._last_call_at
        if waited < min_gap:
            time.sleep(min_gap - waited)

    def _call(
        self,
        system: str,
        user: str,
        schema: dict[str, Any],
        images: list[ImagePart] | None = None,
    ) -> dict[str, Any]:
        """带重试和降级的一次调用。

        重试上限是 self._cfg.max_retries，禁止无限重试；
        429 优先用服务端给的等待时间，否则指数退避 + 抖动。

        参数：
            system: system prompt
            user:   用户内容
            schema: 结构化输出 schema
            images: 要看的图片
        返回：解析好的 dict
        抛出：LlmError（重试用尽或不可恢复的错误）
        """
        models = [self._model]
        if self._fallback_model:
            models.append(str(self._fallback_model))

        last_error: Exception | None = None
        for model in models:
            for attempt in range(self._cfg.max_retries):
                self._throttle()
                try:
                    data, usage = self._complete_json(
                        model, system, user, schema, images or []
                    )
                except LlmQuotaExhausted as exc:
                    # 额度用完，换降级模型或直接报错，不要再重试同一个模型
                    last_error = exc
                    break
                except LlmRateLimited as exc:
                    last_error = exc
                    wait = exc.retry_after
                    if wait is None:
                        wait = min(2.0**attempt + random.uniform(0, 1), 30.0)
                    if attempt == self._cfg.max_retries - 1:
                        break
                    time.sleep(wait)
                    continue
                except LlmError as exc:
                    last_error = exc
                    if attempt == self._cfg.max_retries - 1:
                        break
                    time.sleep(min(2.0**attempt, 10.0))
                    continue
                finally:
                    self._last_call_at = time.monotonic()

                self._usage.append(usage)
                return data

        raise LlmError(
            f"{self.name} 调用失败（已重试 {self._cfg.max_retries} 次"
            f"{'，并试过降级模型' if self._fallback_model else ''}）：{last_error}"
        )

    @staticmethod
    def _parse_json(text: str) -> dict[str, Any]:
        """把模型返回的文本解析成 dict，容忍被 ```json 包起来的情况。

        抛出：LlmError（不是合法 JSON）
        """
        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[-1]
            cleaned = cleaned.rsplit("```", 1)[0]
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise LlmError(f"返回的不是合法 JSON：{cleaned[:200]}") from exc
        if not isinstance(data, dict):
            raise LlmError(f"返回的 JSON 顶层不是对象：{type(data).__name__}")
        return data

    # ---- 三类调用 ----

    def describe_shots(self, task_json: dict[str, Any], prompt: str, images: list[ImagePart]) -> dict[str, dict]:
        """看图，返回每个镜头的语义字段。

        参数：
            task_json: work/tasks/<clip_id>.json 的内容
            prompt:    prompts/analyze_shot.md
            images:    该片段所有镜头的帧图
        返回：{shot_id: {"summary":…, "tags":…, "role":…, "usable":…, "focus_x":…}}
        抛出：LlmError
        """
        user = (
            "下面是一个片段的任务信息（JSON）。按 schema 为每个 shot 返回语义字段。\n\n"
            + json.dumps(task_json, ensure_ascii=False, indent=2)
        )
        data = self._call(prompt, user, SEMANTICS_SCHEMA, images)
        shots = data.get("shots")
        if not isinstance(shots, list):
            raise LlmError("返回里没有 shots 数组")
        return {str(s["shot_id"]): s for s in shots if isinstance(s, dict) and s.get("shot_id")}

    def write_script(self, context: dict[str, Any], prompt: str, style_prompt: str) -> Script:
        """写口播稿。

        参数：
            context:      script.script_context 的结果
            prompt:       prompts/write_script.md
            style_prompt: prompts/styles/<风格>.md
        返回：Script（已通过 Pydantic 校验）
        抛出：LlmError
        """
        system = f"{prompt}\n\n# 风格要求\n\n{style_prompt}"
        user = (
            "下面是 brief 和全部镜头信息（JSON）。按 schema 返回口播稿。\n\n"
            + json.dumps(context, ensure_ascii=False, indent=2)
        )
        data = self._call(system, user, SCRIPT_SCHEMA)
        try:
            return Script.model_validate(data)
        except Exception as exc:
            raise LlmError(f"写稿结果不符合 script schema：{exc}") from exc

    def plan_edl(
        self,
        context: dict[str, Any],
        prompt: str,
        feedback: str | None = None,
    ) -> Edl:
        """排画面。

        参数：
            context:  plan.plan_context 的结果
            prompt:   prompts/plan_edl.md
            feedback: 上一轮的校验错误；带上它让模型针对性修改
        返回：Edl（已通过 Pydantic 校验）
        抛出：LlmError
        """
        user = (
            "下面是口播稿段落、镜头清单和硬性规则（JSON）。按 schema 返回剪辑决策表。\n\n"
            + json.dumps(context, ensure_ascii=False, indent=2)
        )
        if feedback:
            user += (
                "\n\n上一轮的结果没通过校验，请针对下面每一条修改后重新输出完整的决策表：\n"
                + feedback
            )
        data = self._call(prompt, user, EDL_SCHEMA)
        try:
            return Edl.model_validate(data)
        except Exception as exc:
            raise LlmError(f"排片结果不符合 edl schema：{exc}") from exc
