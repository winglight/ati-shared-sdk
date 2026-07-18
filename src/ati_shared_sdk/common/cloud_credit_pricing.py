"""Shared cloud credit pricing helpers."""

from __future__ import annotations

import math
from typing import Any, Mapping


DEFAULT_CREDIT_USD_PRICE = 0.01
DEFAULT_LLM_MARKUP = 2.2
DEFAULT_INPUT_USD_PER_1M = 5.0
DEFAULT_OUTPUT_USD_PER_1M = 22.5


_MODEL_RATE_HINTS: tuple[tuple[str, float, float], ...] = (
    ("gpt-5.5", 5.0, 22.5),
    ("gpt-5.4-mini", 0.375, 2.25),
    ("gpt-5.4-nano", 0.10, 0.625),
    ("gpt-5.4", 2.5, 11.25),
    ("gpt-5.3-codex", 1.75, 14.0),
    ("chat-latest", 5.0, 30.0),
)


def int_from_mapping(payload: Mapping[str, Any], *keys: str) -> int:
    for key in keys:
        try:
            value = int(payload.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return 0


def model_token_rates(model: str | None) -> tuple[float, float]:
    normalized = str(model or "").strip().lower()
    for prefix, input_rate, output_rate in _MODEL_RATE_HINTS:
        if normalized.startswith(prefix):
            return input_rate, output_rate
    return DEFAULT_INPUT_USD_PER_1M, DEFAULT_OUTPUT_USD_PER_1M


def calculate_llm_credits(
    *,
    token_usage: Mapping[str, Any] | None,
    model: str | None = None,
    credit_usd_price: float = DEFAULT_CREDIT_USD_PRICE,
    markup: float = DEFAULT_LLM_MARKUP,
) -> dict[str, Any] | None:
    usage = token_usage if isinstance(token_usage, Mapping) else {}
    prompt_tokens = int_from_mapping(usage, "promptTokens", "prompt_tokens", "inputTokens", "input_tokens")
    completion_tokens = int_from_mapping(
        usage,
        "completionTokens",
        "completion_tokens",
        "outputTokens",
        "output_tokens",
    )
    total_tokens = int_from_mapping(usage, "totalTokens", "total_tokens")
    if total_tokens <= 0 and (prompt_tokens > 0 or completion_tokens > 0):
        total_tokens = prompt_tokens + completion_tokens
    if total_tokens <= 0 or (prompt_tokens <= 0 and completion_tokens <= 0):
        return None

    if prompt_tokens <= 0:
        prompt_tokens = max(total_tokens - completion_tokens, 0)
    if completion_tokens <= 0:
        completion_tokens = max(total_tokens - prompt_tokens, 0)

    input_rate, output_rate = model_token_rates(model)
    raw_cost_usd = ((prompt_tokens * input_rate) + (completion_tokens * output_rate)) / 1_000_000
    charged_cost_usd = raw_cost_usd * max(float(markup or 1.0), 1.0)
    unit_price = max(float(credit_usd_price or DEFAULT_CREDIT_USD_PRICE), 0.0001)
    credits = max(1, int(math.ceil(charged_cost_usd / unit_price)))
    return {
        "credits": credits,
        "algorithm": "weighted_token_cost_v1",
        "promptTokens": prompt_tokens,
        "completionTokens": completion_tokens,
        "totalTokens": total_tokens,
        "inputUsdPer1M": input_rate,
        "outputUsdPer1M": output_rate,
        "rawCostUsd": round(raw_cost_usd, 6),
        "markup": max(float(markup or 1.0), 1.0),
        "creditUsdPrice": unit_price,
    }
