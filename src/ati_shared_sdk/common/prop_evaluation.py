"""Provider-neutral account-path evaluation and Monte Carlo compliance analysis."""

from __future__ import annotations

import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo


@dataclass
class AccountRuleTransition:
    timestamp: str
    session_date: str
    equity: float
    balance: float
    equity_floor: float
    hard_breach: bool
    session_locked: bool
    new_hard_breach: bool
    new_session_lock: bool
    action: str


class AccountRuleState:
    """Incremental generic account-rule state for replay and local execution."""

    def __init__(
        self,
        *,
        risk_spec: Mapping[str, Any],
        initial_balance: float,
        timezone_name: str = "America/Chicago",
        session_reopen_time: str = "17:00",
    ) -> None:
        rules = _rules_by_type(risk_spec)
        floor_rule = (rules.get("equity_floor") or [None])[0]
        params = floor_rule.get("params") if isinstance(floor_rule, Mapping) and isinstance(floor_rule.get("params"), Mapping) else {}
        self.floor_enabled = floor_rule is not None
        self.floor_amount = float(params.get("amount") or 0.0)
        self.upper_lock = float(params.get("upperLock") or initial_balance)
        self.equity_floor = initial_balance - self.floor_amount if self.floor_enabled and self.floor_amount > 0 else float("-inf")
        daily_loss_rule = next((rule for rule in rules.get("period_loss_limit", []) if isinstance(rule.get("params"), Mapping) and rule["params"].get("window") == "trading_session"), None)
        self.daily_loss_amount = _amount(daily_loss_rule) if daily_loss_rule else None
        self.timezone_name = timezone_name
        reopen_hour, reopen_minute = (int(part) for part in session_reopen_time.split(":", 1))
        self.reopen = time(reopen_hour, reopen_minute)
        self.current_session: date | None = None
        self.session_start_balance = float(initial_balance)
        self.last_balance = float(initial_balance)
        self.hard_breach = False
        self.session_locked = False

    def advance(self, *, timestamp: Any, equity: float, balance: float) -> AccountRuleTransition:
        moment = _parse_timestamp(timestamp)
        session = _session_date(moment, self.timezone_name, self.reopen)
        if self.current_session is None:
            self.current_session = session
            self.session_start_balance = self.last_balance
        elif session != self.current_session:
            if self.floor_enabled and self.floor_amount > 0:
                self.equity_floor = min(max(self.equity_floor, self.last_balance - self.floor_amount), self.upper_lock)
            self.current_session = session
            self.session_start_balance = self.last_balance
            self.session_locked = False
        was_hard_breach = self.hard_breach
        was_session_locked = self.session_locked
        if self.floor_enabled and float(equity) <= self.equity_floor:
            self.hard_breach = True
        if self.daily_loss_amount and float(equity) - self.session_start_balance <= -abs(self.daily_loss_amount):
            self.session_locked = True
        self.last_balance = float(balance)
        new_hard_breach = self.hard_breach and not was_hard_breach
        new_session_lock = self.session_locked and not was_session_locked
        action = "flatten_and_halt" if self.hard_breach else "flatten_and_lock_session" if self.session_locked else "allow"
        return AccountRuleTransition(
            timestamp=moment.astimezone(UTC).isoformat(),
            session_date=session.isoformat(),
            equity=float(equity),
            balance=float(balance),
            equity_floor=self.equity_floor,
            hard_breach=self.hard_breach,
            session_locked=self.session_locked,
            new_hard_breach=new_hard_breach,
            new_session_lock=new_session_lock,
            action=action,
        )


def _parse_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _session_date(timestamp: datetime, timezone_name: str, reopen: time) -> date:
    local = timestamp.astimezone(ZoneInfo(timezone_name))
    return local.date() if local.time() < reopen else date.fromordinal(local.date().toordinal() + 1)


def _rules_by_type(risk_spec: Mapping[str, Any]) -> dict[str, list[Mapping[str, Any]]]:
    output: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    groups = risk_spec.get("rules") if isinstance(risk_spec.get("rules"), Mapping) else {}
    for rules in groups.values():
        if not isinstance(rules, Sequence) or isinstance(rules, (str, bytes)):
            continue
        for rule in rules:
            if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                continue
            output[str(rule.get("type") or "")].append(rule)
    return dict(output)


def _amount(rule: Mapping[str, Any], key: str = "amount") -> float | None:
    params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
    try:
        return float(params.get(key))
    except (TypeError, ValueError):
        return None


def _normalize_path(path: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in path:
        try:
            timestamp = _parse_timestamp(item.get("timestamp") or item.get("time"))
            equity = float(item.get("equity") if item.get("equity") is not None else item.get("value"))
        except (TypeError, ValueError):
            continue
        normalized.append({"timestamp": timestamp, "equity": equity})
    normalized.sort(key=lambda item: item["timestamp"])
    return normalized


def evaluate_account_path(
    *,
    risk_spec: Mapping[str, Any],
    equity_path: Sequence[Mapping[str, Any]],
    initial_balance: float,
    timezone_name: str = "America/Chicago",
    session_reopen_time: str = "17:00",
) -> dict[str, Any]:
    """Evaluate hard rules and objectives against a complete intraday path."""

    path = _normalize_path(equity_path)
    if not path:
        return {
            "status": "blocked",
            "passed": False,
            "reason": "intraday equity path is required",
            "requirements": [],
            "metrics": {"intradayPathPointCount": 0},
        }
    reopen_hour, reopen_minute = (int(part) for part in session_reopen_time.split(":", 1))
    reopen = time(reopen_hour, reopen_minute)
    rules = _rules_by_type(risk_spec)
    floor_rule = (rules.get("equity_floor") or [None])[0]
    floor_params = floor_rule.get("params") if isinstance(floor_rule, Mapping) and isinstance(floor_rule.get("params"), Mapping) else {}
    floor_amount = float(floor_params.get("amount") or 0.0)
    upper_lock = float(floor_params.get("upperLock") or initial_balance)
    floor = initial_balance - floor_amount if floor_amount > 0 else float("-inf")
    minimum_distance = float("inf")
    hard_breach: dict[str, Any] | None = None
    session_points: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for point in path:
        session_points[_session_date(point["timestamp"], timezone_name, reopen)].append(point)

    daily_results: list[dict[str, Any]] = []
    prior_balance = initial_balance
    session_lock_count = 0
    daily_loss_rule = next(
        (
            rule
            for rule in rules.get("period_loss_limit", [])
            if isinstance(rule.get("params"), Mapping)
            and rule["params"].get("window") == "trading_session"
        ),
        None,
    )
    daily_loss_amount = _amount(daily_loss_rule) if daily_loss_rule else None
    for session_day in sorted(session_points):
        points = session_points[session_day]
        session_min_equity = min(float(point["equity"]) for point in points)
        for point in points:
            distance = float(point["equity"]) - floor
            minimum_distance = min(minimum_distance, distance)
            if hard_breach is None and floor_rule is not None and distance <= 0:
                hard_breach = {
                    "ruleId": floor_rule.get("ruleId"),
                    "timestamp": point["timestamp"].astimezone(UTC).isoformat(),
                    "equity": float(point["equity"]),
                    "floor": floor,
                }
        ending_balance = float(points[-1]["equity"])
        session_pnl = ending_balance - prior_balance
        dll_hit = bool(daily_loss_amount and session_min_equity - prior_balance <= -abs(daily_loss_amount))
        session_lock_count += int(dll_hit)
        daily_results.append(
            {
                "sessionDate": session_day.isoformat(),
                "startBalance": prior_balance,
                "endingBalance": ending_balance,
                "netPnl": session_pnl,
                "minimumEquity": session_min_equity,
                "sessionLock": dll_hit,
                "equityFloor": floor,
            }
        )
        if floor_rule is not None and floor_amount > 0:
            floor = min(max(floor, ending_balance - floor_amount), upper_lock)
        prior_balance = ending_balance

    total_profit = prior_balance - initial_balance
    profitable_days = [item["netPnl"] for item in daily_results if item["netPnl"] > 0]
    best_day_profit = max(profitable_days, default=0.0)
    best_day_ratio = best_day_profit / total_profit if total_profit > 0 else None
    requirements: list[dict[str, Any]] = []
    if floor_rule is not None:
        requirements.append({"ruleId": floor_rule.get("ruleId"), "type": "equity_floor", "classification": floor_params.get("classification", "hard_breach"), "met": hard_breach is None, "value": minimum_distance, "threshold": 0})
    for rule in rules.get("period_profit_objective", []):
        params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
        amount = _amount(rule)
        if amount is None or amount <= 0:
            continue
        requirements.append({"ruleId": rule.get("ruleId"), "type": "period_profit_objective", "classification": params.get("classification", "objective"), "met": total_profit >= amount, "value": total_profit, "threshold": amount, "window": params.get("window")})
    for rule in rules.get("best_period_ratio", []):
        params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
        try:
            max_ratio = float(params.get("maxRatio"))
        except (TypeError, ValueError):
            continue
        requirements.append({"ruleId": rule.get("ruleId"), "type": "best_period_ratio", "classification": params.get("classification", "objective"), "met": best_day_ratio is not None and best_day_ratio <= max_ratio, "value": best_day_ratio, "threshold": max_ratio})
    for rule_type in ("period_loss_limit", "period_profit_cap"):
        for rule in rules.get(rule_type, []):
            params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
            if params.get("window") != "calendar_month":
                continue
            amount = _amount(rule)
            if amount is None or amount <= 0:
                continue
            met = total_profit > -amount if rule_type == "period_loss_limit" else total_profit < amount
            requirements.append({"ruleId": rule.get("ruleId"), "type": rule_type, "classification": params.get("classification", "local_guard"), "met": met, "value": total_profit, "threshold": amount, "window": "calendar_month"})

    objective_requirements = [item for item in requirements if item.get("classification") == "objective"]
    failed_hard = hard_breach is not None
    passed = not failed_hard and bool(objective_requirements) and all(bool(item["met"]) for item in objective_requirements)
    status = "failed" if failed_hard else "passed" if passed else "incomplete"
    return {
        "status": status,
        "passed": passed,
        "reason": "hard rule breached" if failed_hard else "all objectives met" if passed else "one or more objectives are not met",
        "requirements": requirements,
        "breach": hard_breach,
        "dailyResults": daily_results,
        "metrics": {
            "intradayPathPointCount": len(path),
            "endingBalance": prior_balance,
            "totalNetProfit": total_profit,
            "bestDayProfit": best_day_profit,
            "bestDayRatio": best_day_ratio,
            "sessionLockCount": session_lock_count,
            "minimumDistanceToEquityFloor": minimum_distance if minimum_distance != float("inf") else None,
        },
    }


def _day_blocks(
    equity_path: Sequence[Mapping[str, Any]],
    *,
    initial_balance: float,
    timezone_name: str,
    session_reopen_time: str,
) -> list[list[float]]:
    path = _normalize_path(equity_path)
    reopen_hour, reopen_minute = (int(part) for part in session_reopen_time.split(":", 1))
    reopen = time(reopen_hour, reopen_minute)
    grouped: dict[date, list[float]] = defaultdict(list)
    for point in path:
        grouped[_session_date(point["timestamp"], timezone_name, reopen)].append(float(point["equity"]))
    blocks: list[list[float]] = []
    prior_close = initial_balance
    for session_day in sorted(grouped):
        equities = grouped[session_day]
        blocks.append([value - prior_close for value in equities])
        prior_close = equities[-1]
    return blocks


def run_prop_compliance_monte_carlo(
    *,
    risk_spec: Mapping[str, Any],
    equity_path: Sequence[Mapping[str, Any]],
    initial_balance: float,
    iteration_count: int = 10_000,
    seed: int = 20260721,
    horizon_sessions: int | None = None,
    timezone_name: str = "America/Chicago",
    session_reopen_time: str = "17:00",
    loss_multiplier: float = 1.0,
    include_stress_scenarios: bool = True,
) -> dict[str, Any]:
    blocks = _day_blocks(
        equity_path,
        initial_balance=initial_balance,
        timezone_name=timezone_name,
        session_reopen_time=session_reopen_time,
    )
    if not blocks:
        return {"status": "blocked", "reason": "intraday day blocks are required", "iterationCount": 0, "outcomes": {}}
    iterations = max(int(iteration_count), 1)
    horizon = max(int(horizon_sessions or len(blocks)), 1)
    rng = random.Random(seed)
    counts: dict[str, int] = defaultdict(int, {key: 0 for key in ("passed", "failed", "incomplete", "hard_breach", "session_lock", "profit_target_miss", "consistency_miss")})
    profit_values: list[float] = []
    rules = _rules_by_type(risk_spec)
    floor_rule = (rules.get("equity_floor") or [None])[0]
    floor_params = floor_rule.get("params") if isinstance(floor_rule, Mapping) and isinstance(floor_rule.get("params"), Mapping) else {}
    floor_amount = float(floor_params.get("amount") or 0.0)
    upper_lock = float(floor_params.get("upperLock") or initial_balance)
    profit_target = next((_amount(rule) for rule in rules.get("period_profit_objective", []) if _amount(rule) and _amount(rule) > 0), None)
    consistency_limit = next((float(rule["params"]["maxRatio"]) for rule in rules.get("best_period_ratio", []) if isinstance(rule.get("params"), Mapping) and rule["params"].get("maxRatio") is not None), None)
    daily_loss_rule = next((rule for rule in rules.get("period_loss_limit", []) if isinstance(rule.get("params"), Mapping) and rule["params"].get("window") == "trading_session"), None)
    daily_loss_amount = _amount(daily_loss_rule) if daily_loss_rule else None
    for iteration in range(iterations):
        balance = initial_balance
        floor = initial_balance - floor_amount if floor_rule is not None and floor_amount > 0 else float("-inf")
        hard_breach = False
        session_lock = False
        daily_profits: list[float] = []
        for _day_index in range(horizon):
            block = blocks[rng.randrange(len(blocks))]
            stressed_block = [delta * loss_multiplier if delta < 0 else delta for delta in block]
            session_min = min(balance + delta for delta in stressed_block)
            if floor_rule is not None and session_min <= floor:
                hard_breach = True
                break
            if daily_loss_amount and session_min - balance <= -abs(daily_loss_amount):
                session_lock = True
            day_pnl = stressed_block[-1]
            daily_profits.append(day_pnl)
            balance += day_pnl
            if floor_rule is not None and floor_amount > 0:
                floor = min(max(floor, balance - floor_amount), upper_lock)
        total_profit = balance - initial_balance
        best_day = max((value for value in daily_profits if value > 0), default=0.0)
        ratio = best_day / total_profit if total_profit > 0 else None
        target_met = profit_target is None or total_profit >= profit_target
        consistency_met = consistency_limit is None or (ratio is not None and ratio <= consistency_limit)
        status = "failed" if hard_breach else "passed" if target_met and consistency_met else "incomplete"
        counts[status] += 1
        profit_values.append(total_profit)
        counts["hard_breach"] += int(hard_breach)
        counts["session_lock"] += int(session_lock)
        counts["profit_target_miss"] += int(not target_met)
        counts["consistency_miss"] += int(not consistency_met)
    sorted_profit = sorted(profit_values)
    def percentile(fraction: float) -> float:
        return sorted_profit[min(int((len(sorted_profit) - 1) * fraction), len(sorted_profit) - 1)]
    outcomes = {key: {"count": value, "probability": value / iterations} for key, value in sorted(counts.items())}
    recommendations: list[dict[str, Any]] = []
    hard_probability = float(outcomes.get("hard_breach", {}).get("probability", 0.0))
    target_miss_probability = float(outcomes.get("profit_target_miss", {}).get("probability", 0.0))
    consistency_miss_probability = float(outcomes.get("consistency_miss", {}).get("probability", 0.0))
    if hard_probability > 0.05:
        recommendations.append({"priority": "high", "objective": "reduce_hard_breach_probability", "direction": "reduce position size, loss-per-trade, or correlated exposure", "probability": hard_probability})
    if consistency_miss_probability > 0.10:
        recommendations.append({"priority": "high", "objective": "improve_consistency_probability", "direction": "cap profitable-session concentration and distribute the target across more sessions", "probability": consistency_miss_probability})
    if target_miss_probability > 0.50:
        recommendations.append({"priority": "medium", "objective": "improve_monthly_target_success_probability", "direction": "improve net expectancy or reduce fees/slippage before increasing risk", "probability": target_miss_probability})
    result = {
        "status": "completed",
        "method": "trading_session_block_bootstrap_with_intraday_first_passage",
        "seed": seed,
        "iterationCount": iterations,
        "horizonSessions": horizon,
        "sampledSessionCount": len(blocks),
        "outcomes": outcomes,
        "monthlyTargetSuccessProbability": outcomes.get("passed", {}).get("probability", 0.0),
        "profitDistribution": {"p05": percentile(0.05), "p50": percentile(0.50), "p95": percentile(0.95)},
        "optimizationDirections": recommendations,
        "lossMultiplier": loss_multiplier,
    }
    if include_stress_scenarios:
        scenario_results = [{
            "scenarioId": "baseline",
            "lossMultiplier": loss_multiplier,
            "monthlyTargetSuccessProbability": result["monthlyTargetSuccessProbability"],
            "outcomes": result["outcomes"],
        }]
        for scenario_id, multiplier in (("loss_stress_1_25x", 1.25), ("loss_stress_1_50x", 1.5)):
            stressed = run_prop_compliance_monte_carlo(
                risk_spec=risk_spec,
                equity_path=equity_path,
                initial_balance=initial_balance,
                iteration_count=iterations,
                seed=seed,
                horizon_sessions=horizon,
                timezone_name=timezone_name,
                session_reopen_time=session_reopen_time,
                loss_multiplier=multiplier,
                include_stress_scenarios=False,
            )
            scenario_results.append({
                "scenarioId": scenario_id,
                "lossMultiplier": multiplier,
                "monthlyTargetSuccessProbability": stressed["monthlyTargetSuccessProbability"],
                "outcomes": stressed["outcomes"],
            })
        result["scenarioResults"] = scenario_results
    return result
