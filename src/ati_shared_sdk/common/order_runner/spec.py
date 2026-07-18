from __future__ import annotations

from typing import Any, Mapping

from .types import OrderRunnerValidationIssue

_ALLOWED_ORDER_TYPES = {"MKT", "LMT"}


def validate_order_runner_spec(order_spec: Mapping[str, Any] | None) -> list[OrderRunnerValidationIssue]:
    issues: list[OrderRunnerValidationIssue] = []
    if not isinstance(order_spec, Mapping):
        return [
            OrderRunnerValidationIssue(
                path="orderSpec",
                message="order spec must be an object",
            )
        ]
    schema_version = str(order_spec.get("schemaVersion") or "").strip()
    if schema_version != "order.v2":
        issues.append(
            OrderRunnerValidationIssue(
                path="orderSpec.schemaVersion",
                message="order spec schemaVersion must be order.v2",
            )
        )

    capabilities = _mapping(order_spec.get("capabilities")) or {}
    allowed_types = capabilities.get("allowedOrderTypes") or capabilities.get("allowed_order_types")
    if allowed_types is not None:
        if not isinstance(allowed_types, list):
            issues.append(
                OrderRunnerValidationIssue(
                    path="orderSpec.capabilities.allowedOrderTypes",
                    message="allowedOrderTypes must be a list",
                )
            )
        else:
            unsupported = sorted(
                {
                    str(item).strip().upper()
                    for item in allowed_types
                    if str(item).strip().upper() not in _ALLOWED_ORDER_TYPES
                }
            )
            if unsupported:
                issues.append(
                    OrderRunnerValidationIssue(
                        path="orderSpec.capabilities.allowedOrderTypes",
                        message=f"unsupported order types: {', '.join(unsupported)}",
                    )
                )

    exit_protection = _mapping(order_spec.get("exitProtection") or order_spec.get("exit_protection"))
    if not exit_protection or not _boolish(exit_protection.get("enabled")):
        return issues

    trigger = _mapping(exit_protection.get("trigger"))
    execution = _mapping(exit_protection.get("execution"))
    if trigger is None:
        issues.append(
            OrderRunnerValidationIssue(
                path="orderSpec.exitProtection.trigger",
                message="trigger is required when exitProtection is enabled",
            )
        )
    if execution is None:
        issues.append(
            OrderRunnerValidationIssue(
                path="orderSpec.exitProtection.execution",
                message="execution is required when exitProtection is enabled",
            )
        )
        return issues

    pre_exit_ticks = _number((trigger or {}).get("preExitTicks") or (trigger or {}).get("pre_exit_ticks"))
    if pre_exit_ticks is not None and pre_exit_ticks < 0:
        issues.append(
            OrderRunnerValidationIssue(
                path="orderSpec.exitProtection.trigger.preExitTicks",
                message="preExitTicks must be >= 0",
            )
        )

    primary = _order_type(execution.get("primaryOrderType") or execution.get("primary_order_type") or "LMT")
    if primary not in _ALLOWED_ORDER_TYPES:
        issues.append(
            OrderRunnerValidationIssue(
                path="orderSpec.exitProtection.execution.primaryOrderType",
                message="primaryOrderType must be MKT or LMT",
            )
        )
    if primary == "LMT" and _number(execution.get("maxInitialSlippageTicks") or execution.get("max_initial_slippage_ticks")) is None:
        issues.append(
            OrderRunnerValidationIssue(
                path="orderSpec.exitProtection.execution.maxInitialSlippageTicks",
                message="maxInitialSlippageTicks is required for LMT exit protection",
            )
        )

    retry = _mapping(execution.get("retry")) or {}
    if _boolish(retry.get("enabled")):
        for field in ("timeoutMs", "maxAttempts", "widenTicksPerAttempt"):
            snake = _camel_to_snake(field)
            if _number(retry.get(field) or retry.get(snake)) is None:
                issues.append(
                    OrderRunnerValidationIssue(
                        path=f"orderSpec.exitProtection.execution.retry.{field}",
                        message=f"{field} is required when retry is enabled",
                    )
                )

    fallback = _mapping(execution.get("marketFallback") or execution.get("market_fallback")) or {}
    if _boolish(fallback.get("enabled")) and not (
        _boolish(fallback.get("approved"))
        or _boolish(fallback.get("preApproved"))
        or _boolish(fallback.get("pre_approved"))
        or _boolish(fallback.get("liveApproval"))
        or _boolish(fallback.get("live_approval"))
    ):
        issues.append(
            OrderRunnerValidationIssue(
                path="orderSpec.exitProtection.execution.marketFallback",
                message="market fallback requires deployment pre-approval or explicit live approval",
            )
        )

    return issues


def _mapping(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _boolish(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def _order_type(value: Any) -> str:
    text = str(value or "").strip().upper()
    aliases = {"MARKET": "MKT", "LIMIT": "LMT"}
    return aliases.get(text, text)


def _camel_to_snake(value: str) -> str:
    output = []
    for char in value:
        if char.isupper():
            output.append("_")
            output.append(char.lower())
        else:
            output.append(char)
    return "".join(output).lstrip("_")
