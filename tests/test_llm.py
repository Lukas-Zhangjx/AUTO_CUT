"""llm.base 的公共逻辑：结构化输出解析、重试、降级、用量。

用一个假 provider 替掉真实 SDK，所以不发任何网络请求。
"""

from __future__ import annotations

from typing import Any

import pytest

from autocut.config import LlmConfig
from autocut.llm.base import (
    ImagePart,
    LlmError,
    LlmProvider,
    LlmQuotaExhausted,
    LlmRateLimited,
    Usage,
)
from autocut.llm.usage import usage_append, usage_estimate_cost, usage_summary


class FakeProvider(LlmProvider):
    """按预设脚本依次返回结果或抛异常。"""

    name = "fake"

    def __init__(self, script: list[Any], options: dict[str, Any] | None = None) -> None:
        super().__init__(
            api_key="k",
            options=options or {"model": "fake-1"},
            llm_cfg=LlmConfig(default="fake", timeout=5, max_retries=3),
        )
        self._script = list(script)
        self.calls: list[str] = []

    def _complete_json(
        self,
        model: str,
        system: str,
        user: str,
        schema: dict[str, Any],
        images: list[ImagePart],
    ) -> tuple[dict[str, Any], Usage]:
        self.calls.append(model)
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, Usage(model=model, input_tokens=10, output_tokens=5)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """退避等待在测试里不要真的睡。"""
    monkeypatch.setattr("autocut.llm.base.time.sleep", lambda _s: None)


def _script_payload() -> dict[str, Any]:
    return {
        "title": "德国留子超市比价 vlog",
        "style": "自嘲",
        "chars_per_sec": 4.0,
        "segments": [
            {"seg_id": 1, "text": "今天我又来 Lidl 了。", "est_duration": 3.0, "visual_hint": "门口"}
        ],
    }


def _edl_payload() -> dict[str, Any]:
    return {
        "version": 1,
        "target_duration": 60.0,
        "segments": [
            {
                "seg_id": 1,
                "cuts": [{"shot_id": "c01_s1", "in": 1.0, "out": 4.0}],
                "transition": "cut",
                "reason": "先交代地点",
            }
        ],
    }


def test_write_script_returns_validated_model() -> None:
    provider = FakeProvider([_script_payload()])
    script = provider.write_script({"brief": ""}, "prompt", "style")
    assert script.segments[0].text.startswith("今天")
    assert provider.usage_records()[0].total() == 15


def test_plan_edl_returns_validated_model() -> None:
    provider = FakeProvider([_edl_payload()])
    edl = provider.plan_edl({"segments": []}, "prompt")
    assert edl.segments[0].cuts[0].in_ == 1.0


def test_plan_edl_feedback_reaches_the_model() -> None:
    captured: dict[str, str] = {}

    class Capturing(FakeProvider):
        def _complete_json(self, model, system, user, schema, images):  # type: ignore[no-untyped-def]
            captured["user"] = user
            return super()._complete_json(model, system, user, schema, images)

    provider = Capturing([_edl_payload()])
    provider.plan_edl({"segments": []}, "prompt", feedback="- 第 1 段：时长差 +2.0s")
    assert "时长差 +2.0s" in captured["user"]


def test_bad_payload_is_reported_as_schema_error() -> None:
    provider = FakeProvider([{"title": "t"}])  # 缺 segments
    with pytest.raises(LlmError, match="script schema"):
        provider.write_script({}, "p", "s")


def test_describe_shots_keys_by_shot_id() -> None:
    provider = FakeProvider(
        [
            {
                "shots": [
                    {
                        "shot_id": "c01_s1",
                        "summary": "门口",
                        "tags": ["门口"],
                        "role": ["opening"],
                        "usable": [[1.0, 5.0]],
                        "focus_x": 0.5,
                    }
                ]
            }
        ]
    )
    got = provider.describe_shots({"clip_id": "c01"}, "prompt", [])
    assert got["c01_s1"]["summary"] == "门口"


def test_describe_shots_without_array_is_error() -> None:
    provider = FakeProvider([{"result": []}])
    with pytest.raises(LlmError, match="shots"):
        provider.describe_shots({}, "p", [])


def test_rate_limit_is_retried_then_succeeds() -> None:
    provider = FakeProvider(
        [LlmRateLimited("429", retry_after=0.0), _script_payload()]
    )
    script = provider.write_script({}, "p", "s")
    assert script.title.startswith("德国留子")
    assert len(provider.calls) == 2


def test_retries_are_bounded() -> None:
    provider = FakeProvider([LlmRateLimited("429", retry_after=0.0)] * 5)
    with pytest.raises(LlmError, match="已重试 3 次"):
        provider.write_script({}, "p", "s")
    # 禁止无限重试：恰好 max_retries 次
    assert len(provider.calls) == 3


def test_quota_exhausted_falls_back_to_second_model() -> None:
    provider = FakeProvider(
        [LlmQuotaExhausted("额度用完"), _script_payload()],
        options={"model": "fake-1", "fallback_model": "fake-lite"},
    )
    provider.write_script({}, "p", "s")
    # 额度用完不重试同一个模型，直接换降级模型
    assert provider.calls == ["fake-1", "fake-lite"]


def test_quota_exhausted_without_fallback_raises() -> None:
    provider = FakeProvider([LlmQuotaExhausted("额度用完")])
    with pytest.raises(LlmError, match="额度用完"):
        provider.write_script({}, "p", "s")
    assert provider.calls == ["fake-1"]


def test_parse_json_strips_code_fence() -> None:
    assert LlmProvider._parse_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_parse_json_rejects_non_object() -> None:
    with pytest.raises(LlmError, match="顶层不是对象"):
        LlmProvider._parse_json("[1, 2]")


def test_parse_json_rejects_garbage() -> None:
    with pytest.raises(LlmError, match="不是合法 JSON"):
        LlmProvider._parse_json("不是 json")


def test_image_part_missing_file(tmp_path) -> None:
    with pytest.raises(LlmError, match="帧图不存在"):
        ImagePart.from_path(tmp_path / "nope.jpg")


def test_usage_log_and_summary(tmp_path) -> None:
    log = tmp_path / "logs" / "usage.jsonl"
    usage = Usage(model="deepseek-flash", input_tokens=1000, output_tokens=500)
    usage_append(log, "deepseek", "script", usage)

    assert log.is_file()
    assert "deepseek-flash" in log.read_text(encoding="utf-8")
    assert usage_estimate_cost(usage) > 0
    assert "1 次调用" in usage_summary([usage])


def test_usage_summary_without_calls() -> None:
    assert "没有产生 API 调用" in usage_summary([])


def test_free_tier_summary_says_free() -> None:
    usage = Usage(model="gemini-3.8-flash", input_tokens=5000, output_tokens=800)
    assert "免费额度内" in usage_summary([usage])


def test_provider_factory_rejects_unknown_name() -> None:
    from autocut.config import config_load
    from autocut.llm import llm_get_provider

    with pytest.raises(LlmError, match="未知 provider"):
        llm_get_provider("nope", config_load())
