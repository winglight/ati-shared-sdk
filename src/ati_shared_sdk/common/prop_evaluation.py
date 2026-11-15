"""Provider-neutral account-path evaluation and Monte Carlo compliance analysis."""

from __future__ import annotations

import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo
from .prop_path_rows import normalized_path, session_groups, day_blocks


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


def historical_position_equity_observation(
    *,
    cash: float,
    entry_price: float,
    side: str,
    quantity: float,
    point_value: float,
    bar: Mapping[str, Any],
    protective_stop: float | None = None,
    symbol: str | None = None,
) -> tuple[float, float]:
    """Return close equity and adverse intrabar equity for an open position.

    Historical account limits must observe the bar extreme, not only its close;
    otherwise a 5-minute bar can cross a realtime prop-account limit unnoticed.
    """

    direction = 1.0 if str(side).upper() == "LONG" else -1.0
    close_price = float(bar.get("close"))
    adverse_key = "low" if direction > 0 else "high"
    adverse_price = float(bar.get(adverse_key, close_price))
    scale = float(quantity) * float(point_value) * direction
    close_equity = float(cash) + (close_price - float(entry_price)) * scale
    adverse_equity = float(cash) + (adverse_price - float(entry_price)) * scale
    exposed_equity = min(close_equity, adverse_equity)
    if protective_stop is not None:
        from .historical_runtime.prices import protective_bar_fill

        if not symbol:
            raise ValueError('Protected account observation requires instrument identity')
        stop_fill = protective_bar_fill(symbol=symbol, side=str(side).upper(),
            stop_loss=protective_stop, take_profit=None, open_price=float(bar['open']),
            high=float(bar['high']), low=float(bar['low']))
        if stop_fill is not None:
            # Exposure ends at the existing native stop. A later bar extreme
            # cannot make a more distant account threshold execute first.
            # The shared stop fill keeps the actual adverse open on a gap.
            exposed_equity = max(exposed_equity,
                float(cash) + (stop_fill.price - float(entry_price)) * scale)
    return close_equity, exposed_equity


def historical_account_limit_fill(
    *,
    cash: float,
    entry_price: float,
    side: str,
    quantity: float,
    point_value: float,
    trigger_equity: float,
    bar: Mapping[str, Any],
    symbol: str,
):
    """Resolve an account threshold through the shared executable stop boundary.

    The account threshold is continuous, not an observed tradable quote. Keep
    its theoretical value separate from the adverse executable tick and gap fill.
    A crossed theoretical threshold without a reachable legal tick fails closed.
    """
    from .historical_runtime.prices import protective_bar_fill
    import math

    side = str(side).upper()
    if side not in {"LONG", "SHORT"}:
        raise ValueError("Historical account liquidation requires LONG or SHORT")
    raw_values = (cash, entry_price, quantity, point_value, trigger_equity)
    if not str(symbol).strip() or any(isinstance(value, bool) for value in raw_values):
        raise ValueError("Historical account liquidation requires instrument identity and numeric inputs")
    values = [float(value) for value in raw_values]
    cash, entry_price, quantity, point_value, trigger_equity = values
    if not all(math.isfinite(value) for value in values) or quantity <= 0 or point_value <= 0:
        raise ValueError("Historical account liquidation requires finite inputs and positive exposure")
    direction = 1.0 if side == "LONG" else -1.0
    trigger_price = float(entry_price) + (float(trigger_equity) - float(cash)) / (float(quantity) * float(point_value) * direction)
    fill = protective_bar_fill(
        symbol=symbol, side=side, stop_loss=trigger_price, take_profit=None,
        open_price=float(bar["open"]), high=float(bar["high"]), low=float(bar["low"]),
    )
    if fill is None:
        raise ValueError("Account liquidation threshold has no reachable executable tick in the observed bar")
    return fill


def historical_account_limit_fill_price(
    *,
    cash: float,
    entry_price: float,
    side: str,
    quantity: float,
    point_value: float,
    trigger_equity: float,
    bar: Mapping[str, Any],
    symbol: str,
) -> float:
    """Price-only compatibility entry point; instrument identity is mandatory."""
    return historical_account_limit_fill(
        cash=cash, entry_price=entry_price, side=side, quantity=quantity,
        point_value=point_value, trigger_equity=trigger_equity, bar=bar, symbol=symbol,
    ).price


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

    with normalized_path(equity_path, _normalize_path) as path:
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
        session_points = session_groups(path, _session_date, timezone_name, reopen)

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
    with day_blocks(
        equity_path, normalize=_normalize_path, session_date=_session_date,
        initial_balance=initial_balance,
        timezone_name=timezone_name,
        session_reopen_time=session_reopen_time,
    ) as blocks:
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


def run_prop_program_lifecycle_monte_carlo(
    *,
    equity_path: Sequence[Mapping[str, Any]],
    initial_balance: float,
    program_config: Mapping[str, Any],
    iteration_count: int = 10_000,
    seed: int = 20260801,
    timezone_name: str = "America/Chicago",
    session_reopen_time: str = "17:00",
) -> dict[str, Any]:
    """Simulate Combine -> funded account -> payouts using a versioned program snapshot."""

    with day_blocks(
        equity_path, normalize=_normalize_path, session_date=_session_date,
        initial_balance=initial_balance,
        timezone_name=timezone_name,
        session_reopen_time=session_reopen_time,
    ) as blocks:
        if not blocks:
            return {"status": "blocked", "reason": "intraday day blocks are required"}
        if str(program_config.get("schemaVersion") or "") != "topstep.lifecycle.v1":
            return {"status": "blocked", "reason": "a supported Topstep lifecycle program snapshot is required"}

        combine = program_config.get("combine") if isinstance(program_config.get("combine"), Mapping) else {}
        funded = program_config.get("expressFunded") if isinstance(program_config.get("expressFunded"), Mapping) else {}
        paths = funded.get("paths") if isinstance(funded.get("paths"), Mapping) else {}
        plans = program_config.get("purchasePlans") if isinstance(program_config.get("purchasePlans"), Mapping) else {}
        horizon = max(int(program_config.get("horizonSessions") or 252), 1)
        sessions_per_month = max(int(program_config.get("sessionsPerMonth") or 21), 1)
        iterations = max(int(iteration_count), 1)
        rng = random.Random(seed)
        combine_target = float(combine.get("profitTarget") or 3000)
        combine_consistency = float(combine.get("consistencyLimit") or 0.5)
        combine_mll = float(combine.get("maximumLossLimit") or 2000)
        funded_mll = float(funded.get("maximumLossLimit") or 2000)
        split = float(funded.get("profitSplit") or 0.9)
        minimum_payout = float(funded.get("minimumPayout") or 125)
        max_balance_fraction = float(funded.get("maximumBalanceFractionPerPayout") or 0.5)
        api_monthly = float(program_config.get("projectXApiMonthly") or 0)

        modes = {
            "base": {"dailyLossLimit": None, "doublePayoutCaps": False},
            "responsible": {"dailyLossLimit": 1000.0, "doublePayoutCaps": True},
        }
        mode_results: dict[str, dict[str, Any]] = {
            key: {
                "combinePassDays": [], "combineTerminalDays": [], "combinePassedAll": [], "combineBreaches": 0,
                "paths": {
                    path_key: {
                        "firstPayoutDays": [], "firstPayoutXfaDays": [], "payouts": [],
                        "breaches": 0, "activeDays": [], "activeDaysAll": [], "payoutEventsAll": [],
                    }
                    for path_key in ("standard", "consistency")
                },
            }
            for key in modes
        }

        def day_outcome(block: Sequence[float], daily_limit: float | None) -> tuple[list[float], float]:
            if not daily_limit:
                return list(block), float(block[-1])
            for index, delta in enumerate(block):
                if float(delta) <= -abs(daily_limit):
                    clipped = list(block[: index + 1])
                    # The lifecycle model has equity points rather than tick data,
                    # so model the configured realtime DLL as a stop at its limit.
                    clipped[-1] = -abs(float(daily_limit))
                    return clipped, float(clipped[-1])
            return list(block), float(block[-1])

        def simulate_combine(sample: Sequence[Sequence[float]], daily_limit: float | None) -> tuple[str, int, float]:
            balance_profit = 0.0
            floor = -combine_mll
            daily_profits: list[float] = []
            for day_index, block in enumerate(sample, start=1):
                intraday, pnl = day_outcome(block, daily_limit)
                if min(balance_profit + value for value in intraday) <= floor:
                    return "breached", day_index, balance_profit
                balance_profit += pnl
                daily_profits.append(pnl)
                floor = min(max(floor, balance_profit - combine_mll), 0.0)
                best_day = max((value for value in daily_profits if value > 0), default=0.0)
                ratio = best_day / balance_profit if balance_profit > 0 else float("inf")
                if balance_profit >= combine_target and ratio <= combine_consistency:
                    return "passed", day_index, balance_profit
            return "incomplete", horizon, balance_profit

        def simulate_funded(
            sample: Sequence[Sequence[float]],
            *,
            start_index: int,
            path_key: str,
            daily_limit: float | None,
            doubled_caps: bool,
        ) -> dict[str, Any]:
            path = paths.get(path_key) if isinstance(paths.get(path_key), Mapping) else {}
            cap_key = "responsiblePayoutCap" if doubled_caps else "basePayoutCap"
            payout_cap = float(path.get(cap_key) or 0)
            balance = 0.0
            floor = -funded_mll
            cycle_days: list[float] = []
            first_payout_day: int | None = None
            trader_payout = 0.0
            payout_events: list[tuple[int, float]] = []
            last_day = start_index
            for absolute_index in range(start_index, len(sample)):
                last_day = absolute_index + 1
                intraday, pnl = day_outcome(sample[absolute_index], daily_limit)
                if min(balance + value for value in intraday) <= floor:
                    return {"firstPayoutDay": first_payout_day, "traderPayout": trader_payout, "payoutEvents": payout_events, "breached": True, "activeDays": last_day}
                balance += pnl
                cycle_days.append(pnl)
                floor = min(max(floor, balance - funded_mll), 0.0)
                if path_key == "standard":
                    eligible = sum(1 for value in cycle_days if value >= float(path.get("winningDayMinimum") or 150)) >= int(path.get("winningDayCount") or 5)
                else:
                    cycle_profit = sum(cycle_days)
                    best_day = max((value for value in cycle_days if value > 0), default=0.0)
                    eligible = (
                        len(cycle_days) >= int(path.get("minimumTradingDays") or 3)
                        and cycle_profit > 0
                        and best_day / cycle_profit <= float(path.get("consistencyLimit") or 0.4)
                    )
                gross = min(max(balance, 0.0) * max_balance_fraction, payout_cap)
                if eligible and gross >= minimum_payout:
                    net_payout = gross * split
                    trader_payout += net_payout
                    payout_events.append((last_day, net_payout))
                    balance -= gross
                    floor = 0.0
                    cycle_days = []
                    if first_payout_day is None:
                        first_payout_day = last_day
            return {"firstPayoutDay": first_payout_day, "traderPayout": trader_payout, "payoutEvents": payout_events, "breached": False, "activeDays": last_day}

        for _ in range(iterations):
            sampled = [blocks[rng.randrange(len(blocks))] for _day in range(horizon)]
            for mode_key, mode in modes.items():
                status, combine_day, _profit = simulate_combine(sampled, mode["dailyLossLimit"])
                result = mode_results[mode_key]
                result["combineTerminalDays"].append(combine_day)
                result["combinePassedAll"].append(status == "passed")
                if status == "breached":
                    result["combineBreaches"] += 1
                if status != "passed":
                    for path_key in ("standard", "consistency"):
                        result["paths"][path_key]["activeDaysAll"].append(combine_day)
                        result["paths"][path_key]["payoutEventsAll"].append([])
                    continue
                result["combinePassDays"].append(combine_day)
                for path_key in ("standard", "consistency"):
                    path_result = simulate_funded(
                        sampled,
                        start_index=combine_day,
                        path_key=path_key,
                        daily_limit=mode["dailyLossLimit"],
                        doubled_caps=bool(mode["doublePayoutCaps"]),
                    )
                    bucket = result["paths"][path_key]
                    if path_result["firstPayoutDay"] is not None:
                        bucket["firstPayoutDays"].append(path_result["firstPayoutDay"])
                        bucket["firstPayoutXfaDays"].append(path_result["firstPayoutDay"] - combine_day)
                    bucket["payouts"].append(float(path_result["traderPayout"]))
                    bucket["breaches"] += int(path_result["breached"])
                    bucket["activeDays"].append(int(path_result["activeDays"]))
                    bucket["activeDaysAll"].append(int(path_result["activeDays"]))
                    bucket["payoutEventsAll"].append(list(path_result["payoutEvents"]))

        def quantile(values: Sequence[float | int], fraction: float) -> float | None:
            if not values:
                return None
            ordered = sorted(float(value) for value in values)
            return ordered[min(int((len(ordered) - 1) * fraction), len(ordered) - 1)]

        def probability_within(values: Sequence[int], days: int) -> float:
            return sum(1 for value in values if value <= days) / iterations

        def end_to_end_quantile(success_days: Sequence[int], fraction: float) -> float | None:
            """Quantile across every initial purchaser, treating misses as past horizon."""

            ordered_successes = sorted(float(value) for value in success_days)
            all_path_rank = min(int((iterations - 1) * fraction), iterations - 1)
            return ordered_successes[all_path_rank] if all_path_rank < len(ordered_successes) else None

        summaries: dict[str, Any] = {}
        for mode_key, result in mode_results.items():
            pass_days = result["combinePassDays"]
            combine_summary = {
                "passProbability": len(pass_days) / iterations,
                "breachProbability": result["combineBreaches"] / iterations,
                "p50SessionsToPassConditional": quantile(pass_days, 0.5),
                "p90SessionsToPassConditional": quantile(pass_days, 0.9),
                "p50SessionsToPassEndToEnd": end_to_end_quantile(pass_days, 0.5),
                "p90SessionsToPassEndToEnd": end_to_end_quantile(pass_days, 0.9),
                "passProbabilityWithin30Sessions": probability_within(pass_days, 30),
                "passProbabilityWithin60Sessions": probability_within(pass_days, 60),
                "passProbabilityWithin90Sessions": probability_within(pass_days, 90),
                "passProbabilityWithinHorizon": len(pass_days) / iterations,
            }
            path_summaries: dict[str, Any] = {}
            for path_key, bucket in result["paths"].items():
                first_days = bucket["firstPayoutDays"]
                payouts = bucket["payouts"]
                pass_count = len(pass_days)
                path_summaries[path_key] = {
                    "firstPayoutProbabilityEndToEnd": len(first_days) / iterations,
                    "firstPayoutProbabilityConditionalOnCombine": len(first_days) / pass_count if pass_count else 0.0,
                    "p50SessionsFromPurchaseToFirstPayoutConditional": quantile(first_days, 0.5),
                    "p90SessionsFromPurchaseToFirstPayoutConditional": quantile(first_days, 0.9),
                    "p50SessionsFromPurchaseToFirstPayoutEndToEnd": end_to_end_quantile(first_days, 0.5),
                    "p90SessionsFromPurchaseToFirstPayoutEndToEnd": end_to_end_quantile(first_days, 0.9),
                    "p50SessionsFromXfaToFirstPayoutConditional": quantile(bucket["firstPayoutXfaDays"], 0.5),
                    "p90SessionsFromXfaToFirstPayoutConditional": quantile(bucket["firstPayoutXfaDays"], 0.9),
                    "expectedTraderNetPayoutHorizon": sum(payouts) / iterations,
                    "averageMonthlyTraderNetPayout": (sum(payouts) / iterations) / (horizon / sessions_per_month),
                    "fundedBreachProbabilityConditionalOnCombine": bucket["breaches"] / pass_count if pass_count else 0.0,
                }
            summaries[mode_key] = {"combine": combine_summary, "payoutPaths": path_summaries}

        economics: dict[str, Any] = {}
        time_bucket_months = [1, 2, 4, 5, 6, 9, 12]
        time_buckets: list[dict[str, Any]] = []
        for month in time_bucket_months:
            cutoff = min(month * sessions_per_month, horizon)
            base_summary = summaries["base"]
            time_buckets.append(
                {
                    "months": month,
                    "tradingSessions": cutoff,
                    "combinePassProbability": probability_within(mode_results["base"]["combinePassDays"], cutoff),
                    "payoutPaths": {
                        path_key: {
                            "firstPayoutProbabilityEndToEnd": probability_within(
                                mode_results["base"]["paths"][path_key]["firstPayoutDays"], cutoff
                            ),
                            "expectedTraderNetPayoutToDate": sum(
                                amount
                                for events in mode_results["base"]["paths"][path_key]["payoutEventsAll"]
                                for event_day, amount in events
                                if event_day <= cutoff
                            ) / iterations,
                        }
                        for path_key in base_summary["payoutPaths"]
                    },
                    "plans": {},
                }
            )
        for plan_key, plan_value in plans.items():
            if not isinstance(plan_value, Mapping):
                continue
            mode_key = "responsible" if plan_value.get("dailyLossLimit") else "base"
            result = mode_results[mode_key]
            pass_days = result["combinePassDays"]
            combine_passed_all = result["combinePassedAll"]
            terminal_months = [max(1, (int(day) + sessions_per_month - 1) // sessions_per_month) for day in result["combineTerminalDays"]]
            expected_combine_months = sum(terminal_months) / iterations
            monthly_fee = float(plan_value.get("monthlyFee") or 0)
            activation_fee = float(plan_value.get("activationFee") or 0)
            expected_base_cost = expected_combine_months * monthly_fee + (len(pass_days) / iterations) * activation_fee
            path_economics: dict[str, Any] = {}
            for path_key, bucket in result["paths"].items():
                payout_totals_all = [
                    sum(float(amount) for _event_day, amount in events)
                    for events in bucket["payoutEventsAll"]
                ]
                expected_payout = sum(payout_totals_all) / iterations
                active_months_total = sum(
                    max(1, (day + sessions_per_month - 1) // sessions_per_month)
                    for day in bucket["activeDaysAll"]
                )
                expected_api_months = active_months_total / iterations
                expected_cost = expected_base_cost + expected_api_months * api_monthly
                net_profit = expected_payout - expected_cost
                individual_costs = [
                    max(1, (int(terminal_day) + sessions_per_month - 1) // sessions_per_month) * monthly_fee
                    + (activation_fee if bool(passed) else 0.0)
                    + max(1, (int(active_day) + sessions_per_month - 1) // sessions_per_month) * api_monthly
                    for terminal_day, passed, active_day in zip(
                        result["combineTerminalDays"],
                        combine_passed_all,
                        bucket["activeDaysAll"],
                    )
                ]
                net_cash_outcomes = [
                    payout - cost
                    for payout, cost in zip(payout_totals_all, individual_costs)
                ]
                path_economics[path_key] = {
                    "expectedProgramCost": expected_cost,
                    "expectedCombineSubscriptionMonths": expected_combine_months,
                    "expectedApiSubscriptionMonths": expected_api_months,
                    "projectXApiMonthly": api_monthly,
                    "expectedTraderNetPayout": expected_payout,
                    "expectedNetProfit": net_profit,
                    "medianInitialPurchaserNetCashOutcome": quantile(net_cash_outcomes, 0.5),
                    "probabilityOfPositiveNetCashOutcome": sum(1 for value in net_cash_outcomes if value > 0) / iterations,
                    "expectedNetReturnOnModeledFees": net_profit / expected_cost if expected_cost > 0 else None,
                    "expectedPayoutToModeledFeesMultiple": expected_payout / expected_cost if expected_cost > 0 else None,
                    "roi": net_profit / expected_cost if expected_cost > 0 else None,
                }
            economics[plan_key] = {"mode": mode_key, "paths": path_economics}
            for bucket_summary in time_buckets:
                month = int(bucket_summary["months"])
                cutoff = int(bucket_summary["tradingSessions"])
                subscription_if_pass = month * monthly_fee
                activation_if_pass = activation_fee
                api_if_pass = month * api_monthly
                bucket_plan_paths: dict[str, Any] = {}
                for path_key, bucket in result["paths"].items():
                    expected_subscription = sum(
                        min(max(1, (int(day) + sessions_per_month - 1) // sessions_per_month), month) * monthly_fee
                        for day in result["combineTerminalDays"]
                    ) / iterations
                    expected_activation = sum(1 for day in pass_days if day <= cutoff) * activation_fee / iterations
                    expected_api = sum(
                        min(max(1, (int(day) + sessions_per_month - 1) // sessions_per_month), month) * api_monthly
                        for day in bucket["activeDaysAll"]
                    ) / iterations
                    expected_payout = sum(
                        amount
                        for events in bucket["payoutEventsAll"]
                        for event_day, amount in events
                        if event_day <= cutoff
                    ) / iterations
                    expected_cost = expected_subscription + expected_activation + expected_api
                    bucket_plan_paths[path_key] = {
                        "expectedCostToDate": expected_cost,
                        "expectedCostStructure": {
                            "combineSubscriptions": expected_subscription,
                            "activationFees": expected_activation,
                            "projectXApi": expected_api,
                        },
                        "expectedTraderNetPayoutToDate": expected_payout,
                        "expectedNetProfitToDate": expected_payout - expected_cost,
                        "expectedNetReturnOnModeledFeesToDate": (expected_payout - expected_cost) / expected_cost if expected_cost > 0 else None,
                        "roiToDate": (expected_payout - expected_cost) / expected_cost if expected_cost > 0 else None,
                    }
                bucket_summary["plans"][plan_key] = {
                    "costIfCombinePassesInThisMonth": {
                        "combineSubscriptions": subscription_if_pass,
                        "activationFee": activation_if_pass,
                        "projectXApi": api_if_pass,
                        "total": subscription_if_pass + activation_if_pass + api_if_pass,
                    },
                    "paths": bucket_plan_paths,
                }

        candidates = [
            (
                float(values.get("expectedNetProfit") or 0),
                float(values.get("medianInitialPurchaserNetCashOutcome") or 0),
                plan_key,
                path_key,
            )
            for plan_key, plan in economics.items()
            for path_key, values in (plan.get("paths") or {}).items()
        ]
        best_net, preferred_median_net_cash, preferred_plan, preferred_path = max(
            candidates,
            default=(0.0, 0.0, "none", "none"),
        )
        preferred_mode = str(economics.get(preferred_plan, {}).get("mode") or "base")
        return {
            "status": "completed",
            "schemaVersion": "topstep.lifecycle.result.v1",
            "method": "trading_session_block_bootstrap_with_intraday_first_passage_and_payout_cycles",
            "seed": seed,
            "iterationCount": iterations,
            "horizonSessions": horizon,
            "horizonMonths": horizon / sessions_per_month,
            "sampledSessionCount": len(blocks),
            "profileSnapshot": dict(program_config),
            "combine": summaries[preferred_mode]["combine"],
            "payoutPaths": summaries[preferred_mode]["payoutPaths"],
            "scenarioResults": summaries,
            "economics": economics,
            "timeBuckets": time_buckets,
            "recommendation": {
                "worthIt": best_net > 0 and preferred_median_net_cash > 0,
                "preferredPurchasePlan": preferred_plan,
                "preferredPayoutPath": preferred_path,
                "expectedNetProfit": best_net,
                "medianInitialPurchaserNetCashOutcome": preferred_median_net_cash,
                "basis": "highest expected net profit candidate, with a positive median all-purchaser net cash outcome required for a positive investment conclusion",
            },
            "definitions": {
                "roi": "legacy alias of expectedNetReturnOnModeledFees; this is not return on trading capital",
                "expectedNetReturnOnModeledFees": "(expected trader-net payouts - expected program and ProjectX API costs) / expected modeled fees",
                "medianInitialPurchaserNetCashOutcome": "median of payout minus modeled fees across every initial purchase path, including paths with no payout",
                "conditionalTiming": "fields ending in Conditional use only paths that reached the named milestone",
                "endToEndTiming": "fields ending in EndToEnd include every initial purchase; null means the percentile did not reach the milestone within the horizon",
                "probabilityScope": "one purchase attempt, no paid resets, within the configured horizon",
                "payoutTiming": "payout requested at first eligibility and after each eligibility reset",
                "session": "one Topstep trading session/day, grouped in America/Chicago with the session reopening at 17:00",
                "month": f"{sessions_per_month} trading sessions for Monte Carlo time buckets; billing costs use one monthly charge per bucket month",
            },
            "limitations": [
                "Historical session blocks are sampled with replacement and do not predict future market regimes.",
                "Taxes, resets, slippage beyond the source backtest, account stacking, Live Funded transition, and provider discretion are excluded.",
                "A Daily Loss Limit is modeled as a same-session lock at the first observed path point at or below the limit.",
            ],
        }

