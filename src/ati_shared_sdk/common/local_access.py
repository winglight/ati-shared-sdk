"""Local product capabilities, independent of Studio billing or device grants.

This is availability policy, never user authentication or a trading permission.
Cloud clients must continue to authorize their requests at the Cloud boundary.
"""

LOCAL_ENTITLEMENTS = frozenset({
    "local_trading.enabled", "local_trading.exit_rules.enabled",
    "local_trading.logs.enabled", "local_trading.monitoring.enabled",
    "local_trading.risk.enabled", "local_trading.pnl_calendar.enabled",
    "local_trading.reports.enabled", "local_trading.audit.enabled",
    "local_trading.spec_runtime.enabled", "local_trading.screeners.enabled",
    "local_trading.simulation.enabled",
})


def local_capability_available(entitlement: str) -> bool:
    return entitlement in LOCAL_ENTITLEMENTS
