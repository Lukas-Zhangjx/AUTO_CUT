"""llm.usage：token 用量日志与花费估算。

每次调用都把用量写进 <项目>/logs/usage.jsonl，CLI 结束时打印本次花费估算。
单价是公开价目表的量级估算，只用来提醒"这次大概花了多少"，不是账单。

依赖：llm.base（Usage）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from .base import Usage

# 每百万 token 的美元单价（输入, 输出），用于粗略估算
# 免费档记 0，是提醒"这次没花钱"，不是说该模型永远免费
_PRICES: dict[str, tuple[float, float]] = {
    "gemini-3.8-flash": (0.0, 0.0),
    "gemini-3.5-flash-lite": (0.0, 0.0),
    "deepseek-flash": (0.28, 0.42),
    "claude-sonnet-5-5": (3.0, 15.0),
}

# 认不出模型时按这个量级估，免得完全没有提示
_FALLBACK_PRICE = (1.0, 5.0)


def usage_estimate_cost(usage: Usage) -> float:
    """估算一次调用的美元花费。

    参数：
        usage: 一次调用的用量
    返回：美元金额
    """
    price_in, price_out = _PRICES.get(usage.model, _FALLBACK_PRICE)
    return (
        usage.input_tokens / 1_000_000 * price_in
        + usage.output_tokens / 1_000_000 * price_out
    )


def usage_append(log_path: Path, provider: str, stage: str, usage: Usage) -> None:
    """往 usage.jsonl 追加一条记录。

    参数：
        log_path: 日志文件路径，父目录自动创建
        provider: provider 名
        stage:    analyze | script | plan
        usage:    用量
    返回：无
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "provider": provider,
        "stage": stage,
        "model": usage.model,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cost_usd": round(usage_estimate_cost(usage), 6),
    }
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def usage_summary(records: list[Usage]) -> str:
    """把本次运行的用量汇总成一行可读文本。

    参数：
        records: 本次运行的所有用量记录
    返回：形如 "本次 4 次调用，12.3k token，约 $0.0021" 的字符串
    """
    if not records:
        return "本次没有产生 API 调用（命中缓存或走的是 Agent 模式）"

    tokens = sum(r.total() for r in records)
    cost = sum(usage_estimate_cost(r) for r in records)
    cost_text = "免费额度内" if cost < 1e-6 else f"约 ${cost:.4f}"
    return f"本次 {len(records)} 次调用，{tokens / 1000:.1f}k token，{cost_text}"
