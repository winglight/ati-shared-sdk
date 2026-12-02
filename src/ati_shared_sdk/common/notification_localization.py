"""Localized content builders for system notifications."""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Mapping


def _metric_number(metrics: Mapping[str, Any], key: str) -> float | None:
    value = metrics.get(key)
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed and parsed not in (float("inf"), float("-inf")) else None


def _metric_triggered(metrics: Mapping[str, Any], key: str) -> bool:
    return metrics.get(key) in (1, "1", True, "true")


def _format_metric(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


def _format_percent(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.2f}%"


def _format_remaining_duration(value: Any, metrics: Mapping[str, Any]) -> str:
    raw = str(value or "").strip()
    if not raw or not any("\u3400" <= character <= "\u9fff" for character in raw):
        return raw
    units = (("天", "d"), ("小时", "h"), ("分钟", "m"), ("秒", "s"))
    parts = [
        f"{amount}{suffix}"
        for label, suffix in units
        for amount in [re.search(rf"(\d+(?:\.\d+)?)\s*{label}", raw)]
        if amount is not None
        for amount in [amount.group(1)]
    ]
    if parts:
        return " ".join(parts)
    seconds = _metric_number(metrics, "remaining_seconds")
    return f"{int(seconds)}s" if seconds is not None and seconds > 0 else ""


def build_global_halt_localized_content(
    *, symbol: str, metrics: Mapping[str, Any]
) -> dict[str, dict[str, str]]:
    """Build stable bilingual content for global-halt notifications and runtime logs."""

    scope = str(
        metrics.get("scope")
        or metrics.get("halt_scope")
        or metrics.get("rule_scope")
        or symbol
        or "global"
    )
    until = str(metrics.get("until") or metrics.get("halt_until") or "").strip()
    remaining_duration = _format_remaining_duration(
        metrics.get("remaining_duration"), metrics
    )
    reasons_en: list[str] = []
    reasons_zh: list[str] = []
    if _metric_triggered(metrics, "trigger_drawdown"):
        value = _format_percent(_metric_number(metrics, "drawdown_ratio"))
        threshold = _format_percent(_metric_number(metrics, "max_drawdown_ratio"))
        reasons_en.append(f"Drawdown {value} ≥ threshold {threshold}")
        reasons_zh.append(f"回撤率 {value} ≥ 阈值 {threshold}")
    if _metric_triggered(metrics, "trigger_loss_streak_trades"):
        value = _format_metric(_metric_number(metrics, "loss_streak_trades"))
        threshold = _format_metric(_metric_number(metrics, "max_loss_streak_trades"))
        reasons_en.append(f"Consecutive losing trades {value} ≥ threshold {threshold}")
        reasons_zh.append(f"连续亏损笔数 {value} ≥ 阈值 {threshold}")
    if _metric_triggered(metrics, "trigger_daily_max_loss"):
        value = _format_metric(_metric_number(metrics, "daily_pnl"))
        daily_limit = _metric_number(metrics, "daily_max_loss")
        threshold = _format_metric(-abs(daily_limit)) if daily_limit is not None else "—"
        realized = metrics.get("daily_pnl_basis") == "BROKER_REALIZED_PNL"
        label_en = "Daily realized PnL" if realized else "Daily PnL"
        label_zh = "当日已实现盈亏" if realized else "当日 PnL"
        reasons_en.append(f"{label_en} {value} ≤ threshold {threshold}")
        reasons_zh.append(f"{label_zh} {value} ≤ 阈值 {threshold}")
    if _metric_triggered(metrics, "trigger_loss_streak_days"):
        value = _format_metric(_metric_number(metrics, "loss_streak_days"))
        threshold = _format_metric(
            _metric_number(metrics, "consecutive_loss_days_threshold")
        )
        reasons_en.append(f"Consecutive losing days {value} ≥ threshold {threshold}")
        reasons_zh.append(f"连续亏损天数 {value} ≥ 阈值 {threshold}")
    if not reasons_en:
        reasons_en.append("Global trading halt protection remains active")
        reasons_zh.append("全局停交易保护仍在生效")

    en_parts = [f"Global trading halt triggered (scope: {scope})."]
    zh_parts = [f"全局停交易已触发（范围：{scope}）。"]
    if remaining_duration:
        en_parts.append(f"Remaining interruption: {remaining_duration}.")
        zh_parts.append(f"剩余中断：{remaining_duration}。")
    if until:
        en_parts.append(f"Resume time: {until}.")
        zh_parts.append(f"恢复时间：{until}。")
    en_parts.append(f"Triggered rules: {'; '.join(reasons_en)}.")
    zh_parts.append(f"触发规则：{'；'.join(reasons_zh)}。")
    en_parts.append("Outcome: New positions and order submission are blocked.")
    zh_parts.append("处理结果：停止新开仓与下单。")
    return {
        "en": {
            "title": f"Risk Alert · {scope}",
            "message": " ".join(en_parts),
        },
        "zh": {
            "title": f"风险告警 · {scope}",
            "message": "".join(zh_parts),
        },
    }


def build_service_restart_content(
    *, service_name: str, succeeded: bool, occurred_at: datetime, reason: str, error: str | None = None
) -> dict[str, dict[str, str]]:
    zh_status = "已完成" if succeeded else "未完成"
    en_status = "completed" if succeeded else "failed"
    zh_message = (
        f"{service_name} 服务重启{zh_status}。"
        "此通知仅表示本地研究、回测、模拟或 paper 交易环境的服务状态变化。"
        f"时间：{occurred_at.isoformat()}。原因：{reason}"
    )
    en_message = (
        f"The {service_name} service restart {en_status}. "
        "This notification only indicates a service status change in the local research, "
        "backtesting, simulation, or paper-trading environment. "
        f"Time: {occurred_at.isoformat()}. Reason: {reason}"
    )
    if error:
        zh_message = f"{zh_message}。错误：{error}"
        en_message = f"{en_message}. Error: {error}"
    return {
        "zh": {"title": "服务重启通知", "message": zh_message},
        "en": {"title": "Service Restart Notification", "message": en_message},
    }


def build_ib_gateway_restart_content(
    *, succeeded: bool, occurred_at: datetime, reason: str, error: str | None = None
) -> dict[str, dict[str, str]]:
    zh_status = "已完成" if succeeded else "未完成"
    en_status = "completed" if succeeded else "failed"
    zh_message = (
        f"IB Gateway 连接组件重启{zh_status}。"
        "此通知仅表示本地研究/paper 交易连接环境状态变化，不代表任何真实账户交易或资金管理动作。"
        f"时间：{occurred_at.isoformat()}。原因：{reason}"
    )
    en_message = (
        f"The IB Gateway connection component restart {en_status}. "
        "This notification only indicates a status change in the local research/paper-trading "
        "connection environment and does not represent any live-account trade or fund-management action. "
        f"Time: {occurred_at.isoformat()}. Reason: {reason}"
    )
    if error:
        zh_message = f"{zh_message}。错误：{error}"
        en_message = f"{en_message}. Error: {error}"
    return {
        "zh": {"title": "IB Gateway 连接组件通知", "message": zh_message},
        "en": {"title": "IB Gateway Connection Notification", "message": en_message},
    }


def attach_localized_content(
    metadata: dict[str, Any], content: dict[str, dict[str, str]]
) -> dict[str, Any]:
    return {**metadata, "localized_content": content}


def infer_legacy_localized_content(
    *, title: str | None, message: str, metadata: dict[str, Any]
) -> dict[str, dict[str, str]] | None:
    """Build English UI content for system records created before localization was added."""

    existing = metadata.get("localized_content")
    if isinstance(existing, dict):
        return existing
    service = str(metadata.get("service") or "").strip()
    action = str(metadata.get("action") or "").strip()
    reason = str(metadata.get("reason") or "unknown").strip()
    status = str(metadata.get("status") or "").strip().lower()
    error = metadata.get("error") or metadata.get("detail")

    if title == "市场数据恢复通知" and service == "market_data":
        action_en = {
            "ib_restart": "an IB Gateway restart",
            "service_restart": "a market-data service restart",
        }.get(action, action or "recovery escalation")
        reason_en = {
            "ib_market_data_recovery": "IB market-data recovery",
            "persistent_stream_stale": "the market-data stream remained stale",
            "stream_restart_exhausted": "the stream did not recover after resubscription",
        }.get(reason, reason)
        parts = [f"market-data automatic recovery escalated to {action_en}", f"Reason: {reason_en}"]
        if metadata.get("symbol"):
            parts.append(f"Symbol: {metadata['symbol']}")
        if metadata.get("stream"):
            parts.append(f"Stream: {metadata['stream']}")
        return {
            "zh": {"title": title, "message": message},
            "en": {"title": "Market Data Recovery Notification", "message": ". ".join(parts) + "."},
        }

    if title in {"服务重启通知", "IB Gateway 重启通知", "IB Gateway 连接组件通知"}:
        succeeded = status == "succeeded"
        subject = "IB Gateway" if title != "服务重启通知" else (service or "service")
        en_message = f"The {subject} restart {'completed' if succeeded else 'failed'}. Reason: {reason}"
        if error and not succeeded:
            en_message = f"{en_message}. Error: {error}"
        en_title = "IB Gateway Restart Notification" if title != "服务重启通知" else "Service Restart Notification"
        return {
            "zh": {"title": title, "message": message},
            "en": {"title": en_title, "message": en_message},
        }
    return None
