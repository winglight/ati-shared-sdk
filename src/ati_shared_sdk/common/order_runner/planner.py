from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping
from uuid import uuid4

from .spec import validate_order_runner_spec
from .types import ExecutionAction, ExecutionPlan, ExecutionQuote, ExitExecutionIntent, RuntimeAdapter

_DEFAULT_TICKS: dict[str, Decimal] = {
    "ES": Decimal("0.25"),
    "MES": Decimal("0.25"),
    "NQ": Decimal("0.25"),
    "MNQ": Decimal("0.25"),
    "YM": Decimal("1"),
    "MYM": Decimal("1"),
    "RTY": Decimal("0.1"),
    "M2K": Decimal("0.1"),
}


def build_exit_execution_plan(
    *,
    order_spec: Mapping[str, Any],
    intent: ExitExecutionIntent | Mapping[str, Any],
    quote: ExecutionQuote | Mapping[str, Any],
    runtime_adapter: RuntimeAdapter = "live",
    attempt: int = 1,
    market_fallback_approved: bool = False,
) -> ExecutionPlan:
    parsed_intent = intent if isinstance(intent, ExitExecutionIntent) else ExitExecutionIntent.model_validate(intent)
    parsed_quote = quote if isinstance(quote, ExecutionQuote) else ExecutionQuote.model_validate(quote)
    spec_id = _text(order_spec.get("orderSpecId") or order_spec.get("order_spec_id") or parsed_intent.order_spec_id)
    tick_size = _tick_size(parsed_intent.symbol, order_spec)
    issues = validate_order_runner_spec(order_spec)
    errors = [issue for issue in issues if issue.severity == "error"]
    if errors:
        return _plan(
            intent=parsed_intent,
            runtime_adapter=runtime_adapter,
            spec_id=spec_id,
            status="rejected",
            reason="order_spec_invalid",
            tick_size=tick_size,
            attempt=attempt,
            actions=[
                ExecutionAction(
                    type="REJECT",
                    reason="order_spec_invalid",
                    metadata={"issues": [issue.model_dump() for issue in errors]},
                )
            ],
        )

    exit_protection = _mapping(order_spec.get("exitProtection") or order_spec.get("exit_protection")) or {}
    trigger = _mapping(exit_protection.get("trigger")) or {}
    execution = _mapping(exit_protection.get("execution")) or {}
    target = float(parsed_intent.target_stop_price)
    pre_exit_ticks = _number(trigger.get("preExitTicks") or trigger.get("pre_exit_ticks"), 0.0)
    pre_exit_price = _pre_exit_price(
        target=target,
        position_side=parsed_intent.position_side,
        tick_size=tick_size,
        pre_exit_ticks=pre_exit_ticks,
    )
    market_price = _market_price(parsed_intent, parsed_quote)
    if market_price is None:
        return _plan(
            intent=parsed_intent,
            runtime_adapter=runtime_adapter,
            spec_id=spec_id,
            status="rejected",
            reason="quote_unavailable",
            tick_size=tick_size,
            attempt=attempt,
            pre_exit_price=pre_exit_price,
            actions=[ExecutionAction(type="REJECT", reason="quote_unavailable")],
        )
    if not _triggered(
        position_side=parsed_intent.position_side,
        market_price=market_price,
        pre_exit_price=pre_exit_price,
    ):
        return _plan(
            intent=parsed_intent,
            runtime_adapter=runtime_adapter,
            spec_id=spec_id,
            status="armed",
            reason="pre_exit_not_triggered",
            tick_size=tick_size,
            attempt=attempt,
            pre_exit_price=pre_exit_price,
            trigger_price=market_price,
            trace={"marketPrice": market_price},
        )

    primary_order_type = _order_type(execution.get("primaryOrderType") or execution.get("primary_order_type") or "LMT")
    if primary_order_type == "MKT":
        return _market_plan(
            intent=parsed_intent,
            runtime_adapter=runtime_adapter,
            spec_id=spec_id,
            tick_size=tick_size,
            attempt=attempt,
            pre_exit_price=pre_exit_price,
            trigger_price=market_price,
            reason="primary_market_exit",
            fallback_used=False,
        )

    retry = _mapping(execution.get("retry")) or {}
    max_attempts = int(_number(retry.get("maxAttempts") or retry.get("max_attempts"), 1))
    fallback = _mapping(execution.get("marketFallback") or execution.get("market_fallback")) or {}
    fallback_enabled = _boolish(fallback.get("enabled"))
    fallback_pre_approved = (
        _boolish(fallback.get("approved"))
        or _boolish(fallback.get("preApproved"))
        or _boolish(fallback.get("pre_approved"))
        or _boolish(fallback.get("liveApproval"))
        or _boolish(fallback.get("live_approval"))
    )
    requires_review = _boolish(fallback.get("requiresHumanReview") or fallback.get("requires_human_review"))
    if attempt > max_attempts and fallback_enabled:
        if requires_review and not (market_fallback_approved or fallback_pre_approved):
            return _plan(
                intent=parsed_intent,
                runtime_adapter=runtime_adapter,
                spec_id=spec_id,
                status="review_required",
                reason="market_fallback_requires_review",
                tick_size=tick_size,
                attempt=attempt,
                pre_exit_price=pre_exit_price,
                trigger_price=market_price,
                actions=[
                    ExecutionAction(
                        type="REVIEW_REQUIRED",
                        reason="market_fallback_requires_review",
                        metadata={"attempt": attempt, "maxAttempts": max_attempts},
                    )
                ],
            )
        return _market_plan(
            intent=parsed_intent,
            runtime_adapter=runtime_adapter,
            spec_id=spec_id,
            tick_size=tick_size,
            attempt=attempt,
            pre_exit_price=pre_exit_price,
            trigger_price=market_price,
            reason="market_fallback_exit",
            fallback_used=True,
        )
    if attempt > max_attempts:
        return _plan(
            intent=parsed_intent,
            runtime_adapter=runtime_adapter,
            spec_id=spec_id,
            status="rejected",
            reason="retry_exhausted_without_fallback",
            tick_size=tick_size,
            attempt=attempt,
            pre_exit_price=pre_exit_price,
            trigger_price=market_price,
            actions=[ExecutionAction(type="REJECT", reason="retry_exhausted_without_fallback")],
        )

    limit_price, limit_trace = _limit_price(
        order_spec=order_spec,
        intent=parsed_intent,
        quote=parsed_quote,
        target=target,
        tick_size=tick_size,
        attempt=attempt,
    )
    action = ExecutionAction(
        type="SUBMIT_ORDER",
        orderType="LMT",
        side=parsed_intent.side,
        quantity=parsed_intent.quantity,
        limitPrice=limit_price,
        timeInForce=_time_in_force(order_spec),
        metadata={
            "close_position": True,
            "reduce_only": True,
            "target_stop_price": target,
            "attempt": attempt,
            **limit_trace,
        },
    )
    return _plan(
        intent=parsed_intent,
        runtime_adapter=runtime_adapter,
        spec_id=spec_id,
        status="planned",
        reason="limit_exit_planned",
        tick_size=tick_size,
        attempt=attempt,
        pre_exit_price=pre_exit_price,
        trigger_price=market_price,
        actions=[action],
        trace={"marketPrice": market_price, **limit_trace},
    )


def _market_plan(
    *,
    intent: ExitExecutionIntent,
    runtime_adapter: RuntimeAdapter,
    spec_id: str | None,
    tick_size: float,
    attempt: int,
    pre_exit_price: float | None,
    trigger_price: float | None,
    reason: str,
    fallback_used: bool,
) -> ExecutionPlan:
    return _plan(
        intent=intent,
        runtime_adapter=runtime_adapter,
        spec_id=spec_id,
        status="planned",
        reason=reason,
        tick_size=tick_size,
        attempt=attempt,
        pre_exit_price=pre_exit_price,
        trigger_price=trigger_price,
        actions=[
            ExecutionAction(
                type="SUBMIT_ORDER",
                orderType="MKT",
                side=intent.side,
                quantity=intent.quantity,
                metadata={
                    "close_position": True,
                    "reduce_only": True,
                    "target_stop_price": intent.target_stop_price,
                    "attempt": attempt,
                    "fallback_used": fallback_used,
                },
            )
        ],
    )


def _limit_price(
    *,
    order_spec: Mapping[str, Any],
    intent: ExitExecutionIntent,
    quote: ExecutionQuote,
    target: float,
    tick_size: float,
    attempt: int,
) -> tuple[float, dict[str, Any]]:
    exit_protection = _mapping(order_spec.get("exitProtection") or order_spec.get("exit_protection")) or {}
    execution = _mapping(exit_protection.get("execution")) or {}
    retry = _mapping(execution.get("retry")) or {}
    max_slippage_ticks = _number(
        execution.get("maxInitialSlippageTicks") or execution.get("max_initial_slippage_ticks"),
        0.0,
    )
    widen_ticks = _number(retry.get("widenTicksPerAttempt") or retry.get("widen_ticks_per_attempt"), 0.0)
    passive_offset_ticks = _number(execution.get("passiveOffsetTicks") or execution.get("passive_offset_ticks"), 0.0)
    if intent.position_side == "LONG":
        reference = _first_number(quote.bid, quote.last, intent.trigger_price)
        floor = target - max_slippage_ticks * tick_size
        raw = max((reference or target) - passive_offset_ticks * tick_size, floor)
        raw -= max(attempt - 1, 0) * widen_ticks * tick_size
    else:
        reference = _first_number(quote.ask, quote.last, intent.trigger_price)
        ceiling = target + max_slippage_ticks * tick_size
        raw = min((reference or target) + passive_offset_ticks * tick_size, ceiling)
        raw += max(attempt - 1, 0) * widen_ticks * tick_size
    limit = _round_to_tick(raw, tick_size)
    return limit, {
        "reference_price": reference,
        "max_initial_slippage_ticks": max_slippage_ticks,
        "widen_ticks_per_attempt": widen_ticks,
        "attempt_slippage_ticks": round(abs(limit - target) / tick_size, 6),
    }


def _plan(
    *,
    intent: ExitExecutionIntent,
    runtime_adapter: RuntimeAdapter,
    spec_id: str | None,
    status: str,
    reason: str,
    tick_size: float,
    attempt: int,
    pre_exit_price: float | None = None,
    trigger_price: float | None = None,
    actions: list[ExecutionAction] | None = None,
    trace: dict[str, Any] | None = None,
) -> ExecutionPlan:
    return ExecutionPlan(
        planId=f"exec-plan-{uuid4().hex[:20]}",
        intentId=intent.intent_id,
        orderSpecId=spec_id,
        runtimeAdapter=runtime_adapter,
        status=status,
        reason=reason,
        targetStopPrice=intent.target_stop_price,
        preExitPrice=pre_exit_price,
        triggerPrice=trigger_price,
        tickSize=tick_size,
        attempt=attempt,
        actions=actions or [],
        trace=trace or {},
    )


def _pre_exit_price(*, target: float, position_side: str, tick_size: float, pre_exit_ticks: float) -> float:
    offset = pre_exit_ticks * tick_size
    raw = target + offset if position_side == "LONG" else target - offset
    return _round_to_tick(raw, tick_size)


def _triggered(*, position_side: str, market_price: float, pre_exit_price: float) -> bool:
    return market_price <= pre_exit_price if position_side == "LONG" else market_price >= pre_exit_price


def _market_price(intent: ExitExecutionIntent, quote: ExecutionQuote) -> float | None:
    if intent.trigger_price is not None:
        return float(intent.trigger_price)
    return _first_number(quote.last, quote.bid, quote.ask)


def _tick_size(symbol: str, order_spec: Mapping[str, Any]) -> float:
    exit_protection = _mapping(order_spec.get("exitProtection") or order_spec.get("exit_protection")) or {}
    configured = _number(exit_protection.get("tickSize") or exit_protection.get("tick_size"), None)
    if configured and configured > 0:
        return configured
    normalized = str(symbol or "").strip().upper()
    for root, tick in _DEFAULT_TICKS.items():
        if normalized == root or normalized.startswith(root):
            return float(tick)
    return 0.01


def _time_in_force(order_spec: Mapping[str, Any]) -> str:
    defaults = _mapping(order_spec.get("defaults")) or {}
    return str(defaults.get("timeInForce") or defaults.get("time_in_force") or "DAY").strip().upper() or "DAY"


def _round_to_tick(value: float, tick_size: float) -> float:
    tick = Decimal(str(tick_size))
    quantized = (Decimal(str(value)) / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick
    return float(quantized)


def _mapping(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _boolish(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _number(value: Any, default: float | None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _order_type(value: Any) -> str:
    text = str(value or "").strip().upper()
    aliases = {"MARKET": "MKT", "LIMIT": "LMT"}
    return aliases.get(text, text)


def _first_number(*values: Any) -> float | None:
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        return number
    return None


def _text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None
