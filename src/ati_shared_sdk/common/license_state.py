"""Shared local licensing state helpers used by the backend and watchdog."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import secrets
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Mapping, Literal
from uuid import uuid4

try:  # pragma: no cover - dependency is required by production runtime
    import redis
except Exception:  # pragma: no cover - exercised only in minimal test environments
    redis = None  # type: ignore[assignment]

UTC = timezone.utc

DEFAULT_TRIAL_DAYS = 1
# License artifacts are credentials and installation identity, not logs.  Keep them
# below data/ so normal log rotation and release unpacking cannot silently turn a
# bound runtime into a new installation.
DEFAULT_STATE_FILENAME = "data/license/license_state.json"
DEFAULT_INSTALL_SECRET_FILENAME = "data/license/install_secret"
LEGACY_STATE_FILENAME = "logs/license_state.json"
LEGACY_INSTALL_SECRET_FILENAME = "logs/license_install_secret"
DEFAULT_OFFLINE_GRACE_HOURS = 24
DEFAULT_EULA_VERSION = "draft-2026-05-08"
DEFAULT_LOCAL_INSTALLATION_BOOTSTRAP_PATH = "/cloud/local-installations/bootstrap"
RUNTIME_STATE_CACHE_PREFIX = "license:runtime-state"
RUNTIME_STATE_CACHE_TTL_SECONDS = 3600
LOCAL_LICENSE_REDIS_KEY_PREFIX = "license:local-runtime:state"
# The API gateway checks the local license state for most requests.  It must not
# perform a synchronous Redis round trip for every concurrent dashboard request:
# that would both serialize the async event loop and amplify a transient Redis
# stall into a slow page load.  State writes still invalidate this cache.
DEFAULT_LOCAL_LICENSE_MEMORY_CACHE_TTL_SECONDS = 1.0
DEFAULT_LOCAL_LICENSE_REDIS_SOCKET_TIMEOUT_SECONDS = 1.0
_INSTALL_SECRET_CACHE: dict[Path, str] = {}
_INSTALL_SECRET_LOCK = RLock()

SERVICE_NAME_ALIASES = {
    "core": "api",
    "studio": "strategy_studio",
    "strategy-studio": "strategy_studio",
    "strategy_studio": "strategy_studio",
    "strategy-spec": "strategy_spec",
    "strategy_spec": "strategy_spec",
    "strategy-spec-service": "strategy_spec",
    "agents-service": "agents",
    "audit-service": "audit",
    "simulation-service": "simulation",
    "simulation": "simulation",
    "sim": "simulation",
    "sim-service": "simulation",
    "sim_service": "simulation",
    "market-data": "market_data",
    "market-data-service": "market_data",
    "broker-runner": "broker_runner",
    "broker-runner-service": "broker_runner",
    "broker_runner": "broker_runner",
    "service-watchdog": "service-watchdog",
}

BASE_ALLOWED_SERVICES = [
    "api",
    "broker_runner",
    "account",
    "orders",
    "market_data",
    "risk",
    "strategy",
    "audit",
    "simulation",
    "strategy_spec",
    "frontend",
    "service-watchdog",
]

PRO_ALLOWED_SERVICES = BASE_ALLOWED_SERVICES + [
    "agents",
    "strategy_studio",
]

BOOTSTRAP_ALLOWED_SERVICES = [
    "api",
    "frontend",
    "service-watchdog",
]

ONBOARDING_REASON_MEMBERSHIP_EXPIRED = "membership_expired"
ONBOARDING_REASON_CLOUD_MEMBERSHIP_UNBOUND = "cloud_membership_unbound"
ONBOARDING_REASON_TRIAL_ENDED = "trial_ended"

CLOUD_TO_LOCAL_SERVICE_MAP = {
    "core": ["api", "broker_runner", "account", "frontend", "service-watchdog"],
    "market_data": ["market_data", "broker_runner"],
    "orders": ["orders", "broker_runner"],
    "risk": ["risk"],
    "strategy": ["strategy"],
    "agents": ["agents"],
    "audit": ["audit"],
    "sim": ["simulation"],
    "simulation": ["simulation"],
    "strategy_spec": ["strategy_spec"],
}

BROKER_RUNNER_DEPENDENT_SERVICES = frozenset({"account", "orders", "market_data"})
LOCAL_SERVICE_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "account": ("broker_runner",),
    "orders": ("broker_runner",),
    "market_data": ("broker_runner",),
    "risk": ("market_data",),
    "strategy": ("market_data", "orders", "risk"),
    "strategy_spec": ("market_data", "orders", "risk"),
}


def cloud_license_sync_enabled() -> bool:
    token = str(os.getenv("ATI_CLOUD_LICENSE_SYNC_ENABLED", "0")).strip().lower()
    return token in {"1", "true", "yes", "on"}


def default_cloud_gateway_url() -> str:
    explicit = os.getenv("ATI_CLOUD_GATEWAY_URL") or os.getenv("CLOUD_GATEWAY_URL")
    if explicit:
        return explicit.rstrip("/")
    app_env = str(os.getenv("APP_ENV") or "").strip().lower()
    if app_env in {"development", "dev", "local"}:
        return "http://localhost:8200"
    return (
        "https://ati-gateway.broyustudio.com"
    ).rstrip("/")


def default_cloud_session_token() -> str:
    return os.getenv("ATI_CLOUD_SESSION_TOKEN") or ""


def default_cloud_session_cookie_name() -> str:
    return os.getenv("ATI_CLOUD_SESSION_COOKIE_NAME") or os.getenv(
        "CLOUD_SESSION_COOKIE_NAME",
        "ati_cloud_session",
    )


def build_cloud_session_cookie_header(session_token: str) -> str:
    return f"{default_cloud_session_cookie_name()}={session_token}"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _isoformat(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat()


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_license_state_path() -> Path:
    override = os.getenv("ATI_LICENSE_STATE_PATH")
    if override and override.strip():
        return Path(override).expanduser()
    return (_project_root() / DEFAULT_STATE_FILENAME).resolve()


def default_install_secret_path() -> Path:
    override = os.getenv("ATI_LICENSE_INSTALL_SECRET_PATH")
    if override and override.strip():
        return Path(override).expanduser()
    return (_project_root() / DEFAULT_INSTALL_SECRET_FILENAME).resolve()


def _legacy_license_state_path() -> Path:
    return (_project_root() / LEGACY_STATE_FILENAME).resolve()


def _legacy_install_secret_path() -> Path:
    return (_project_root() / LEGACY_INSTALL_SECRET_FILENAME).resolve()


def _uses_default_license_artifact_path(path: Path, *, secret: bool = False) -> bool:
    """Only migrate the old in-repository location for the default paths.

    Explicit paths are operator-owned and must never be populated implicitly.
    """

    if secret:
        return not bool(str(os.getenv("ATI_LICENSE_INSTALL_SECRET_PATH") or "").strip()) and path == default_install_secret_path()
    return not bool(str(os.getenv("ATI_LICENSE_STATE_PATH") or "").strip()) and path == default_license_state_path()


def _migrate_legacy_license_artifact(path: Path, *, secret: bool = False) -> None:
    if path.exists() or not _uses_default_license_artifact_path(path, secret=secret):
        return
    legacy_path = _legacy_install_secret_path() if secret else _legacy_license_state_path()
    if not legacy_path.exists():
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(legacy_path.read_bytes())
    except OSError:
        # A missing migration must not prevent the normal first-install flow.
        return


def ensure_install_secret(path: Path | None = None) -> str:
    target = (path or default_install_secret_path()).resolve()
    with _INSTALL_SECRET_LOCK:
        cached = _INSTALL_SECRET_CACHE.get(target)
        if cached:
            return cached
        _migrate_legacy_license_artifact(target, secret=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            text = target.read_text(encoding="utf-8").strip()
            if text:
                _INSTALL_SECRET_CACHE[target] = text
                return text
        secret = secrets.token_hex(32)
        target.write_text(secret, encoding="utf-8")
        _INSTALL_SECRET_CACHE[target] = secret
        return secret


def compute_machine_fingerprint(*, install_secret: str | None = None) -> str:
    secret = install_secret or ensure_install_secret()
    host = platform.node().strip().lower() or "unknown-host"
    os_name = platform.system().strip().lower() or "unknown-os"
    arch = platform.machine().strip().lower() or "unknown-arch"
    payload = "|".join((host, os_name, arch, secret))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _base_plan_catalog() -> list[dict[str, Any]]:
    return [
        {
            "code": "starter",
            "name": "Starter",
            "default_trial_days": DEFAULT_TRIAL_DAYS,
            "monthly_price": 29,
            "yearly_price": 290,
            "annual_discount_percent": 17,
            "allowed_services": list(BASE_ALLOWED_SERVICES),
        },
        {
            "code": "pro",
            "name": "Pro",
            "default_trial_days": DEFAULT_TRIAL_DAYS,
            "monthly_price": 79,
            "yearly_price": 790,
            "annual_discount_percent": 17,
            "allowed_services": list(PRO_ALLOWED_SERVICES),
        },
    ]


def build_plan_catalog(overrides: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    plans = _base_plan_catalog()
    plan_overrides = overrides if isinstance(overrides, Mapping) else {}
    normalized: list[dict[str, Any]] = []
    for plan in plans:
        current = dict(plan)
        override = plan_overrides.get(plan["code"])
        if isinstance(override, Mapping):
            if isinstance(override.get("default_trial_days"), int):
                current["default_trial_days"] = max(1, int(override["default_trial_days"]))
            if isinstance(override.get("monthly_price"), int):
                current["monthly_price"] = max(0, int(override["monthly_price"]))
            if isinstance(override.get("yearly_price"), int):
                current["yearly_price"] = max(0, int(override["yearly_price"]))
            if isinstance(override.get("annual_discount_percent"), int):
                current["annual_discount_percent"] = max(
                    0, int(override["annual_discount_percent"])
                )
            if isinstance(override.get("allowed_services"), list):
                current["allowed_services"] = [
                    normalize_service_name(str(item))
                    for item in override["allowed_services"]
                    if normalize_service_name(str(item))
                ]
        normalized.append(current)
    return normalized


def _plan_by_code(plan_code: str | None, *, overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    plans = {plan["code"]: plan for plan in build_plan_catalog(overrides)}
    return plans.get((plan_code or "pro").strip().lower(), plans["pro"])


def normalize_service_name(value: str | None) -> str:
    token = (value or "").strip().lower()
    if not token:
        return ""
    return SERVICE_NAME_ALIASES.get(token, token.replace("-", "_"))


def _service_policies(allowed_services: list[str]) -> dict[str, dict[str, Any]]:
    return {
        "audit": {
            "enabled": "audit" in allowed_services,
            "nav_visible": "audit" in allowed_services,
        },
        "agents": {
            "enabled": "agents" in allowed_services,
            "nav_visible": "agents" in allowed_services,
        },
        "strategy_studio": {
            "enabled": "strategy_studio" in allowed_services,
            "nav_visible": "strategy_studio" in allowed_services,
        },
        "strategy_spec": {
            "enabled": "strategy_spec" in allowed_services,
            "nav_visible": False,
        },
        "simulation": {
            "enabled": "simulation" in allowed_services,
            "nav_visible": False,
        },
    }


def _local_services_from_cloud(cloud_services: list[Any]) -> list[str]:
    result: list[str] = []
    for item in cloud_services:
        raw_token = str(item).strip()
        cloud_token = raw_token.lower().replace("-", "_")
        normalized_token = normalize_service_name(raw_token)
        mapped = CLOUD_TO_LOCAL_SERVICE_MAP.get(
            cloud_token,
            CLOUD_TO_LOCAL_SERVICE_MAP.get(normalized_token, [normalized_token]),
        )
        for service in mapped:
            normalized = normalize_service_name(service)
            if normalized and normalized not in result:
                result.append(normalized)
    return _expand_allowed_services(result)


def _expand_allowed_services(services: list[Any]) -> list[str]:
    result: list[str] = []
    pending = [normalize_service_name(str(item)) for item in services]
    while pending:
        item = pending.pop(0)
        if not item:
            continue
        normalized = normalize_service_name(item)
        if not normalized or normalized in result:
            continue
        result.append(normalized)
        for dependency in LOCAL_SERVICE_DEPENDENCIES.get(normalized, ()):
            dependency_name = normalize_service_name(dependency)
            if dependency_name and dependency_name not in result:
                pending.append(dependency_name)
    for item in services:
        normalized = normalize_service_name(str(item))
        if normalized and normalized not in result:
            result.append(normalized)
    if (
        "broker_runner" not in result
        and any(service in result for service in BROKER_RUNNER_DEPENDENT_SERVICES)
    ):
        result.append("broker_runner")
    return result


def _cloud_runtime_lease_to_local(
    *,
    state: Mapping[str, Any],
    environment: Mapping[str, Any],
    lease: Mapping[str, Any],
) -> dict[str, Any]:
    allowed_services = _local_services_from_cloud(list(lease.get("allowedServices") or []))
    now = _utc_now()
    return {
        "iss": "ati-cloud-platform",
        "aud": "ati-local-runtime",
        "sub": str(environment.get("id") or lease.get("environmentId") or ""),
        "tenant_id": str(environment.get("tenantId") or lease.get("tenantId") or ""),
        "user_id": str(environment.get("userId") or lease.get("userId") or ""),
        "cloud_lease_id": str(lease.get("id") or ""),
        "is_admin": bool(lease.get("isAdmin") is True),
        "license_status": str(lease.get("status") or "active"),
        "allowed_services": allowed_services,
        "entitlements": dict(lease.get("entitlements") or {}),
        "machine_fingerprint_hash": state.get("machine_fingerprint_hash"),
        "issued_at": str(lease.get("createdAt") or now.isoformat()),
        "expires_at": str(lease.get("expiresAt") or now.isoformat()),
        "offline_hard_deadline_at": str(
            lease.get("offlineHardDeadlineAt") or (now + timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)).isoformat()
        ),
        "last_heartbeat_at": lease.get("lastHeartbeatAt"),
        "renewed_at": lease.get("renewedAt"),
        "token_version": 1,
        "jti": str(lease.get("id") or f"lease_{uuid4().hex[:16]}"),
    }


def _default_state(*, install_secret: str | None = None) -> dict[str, Any]:
    install_secret = install_secret or ensure_install_secret()
    now = _utc_now()
    allowed_services = _expand_allowed_services(list(PRO_ALLOWED_SERVICES))
    return {
        "license_state": "trialing",
        "environment_id": None,
        "install_id": f"inst_{uuid4().hex[:12]}",
        "installed_at": None,
        "binding_grace_expires_at": None,
        "machine_fingerprint_hash": compute_machine_fingerprint(install_secret=install_secret),
        "activation_required": False,
        "activation_session_id": None,
        "last_online_at": None,
        "updated_at": now.isoformat(),
        "subscription": {
            "status": "trialing",
            "plan_code": "pro",
            "billing_interval": "monthly",
            "trial_days": DEFAULT_TRIAL_DAYS,
            "trial_ends_at": None,
            "current_period_end": None,
            "auto_convert_to_billing_interval": "monthly",
        },
        "runtime_lease": None,
        "allowed_services": allowed_services,
        "service_policies": _service_policies(allowed_services),
        "plan_overrides": {},
        "available_plans": build_plan_catalog(),
        "activation_sessions": {},
        "eula": {
            "current_version": DEFAULT_EULA_VERSION,
            "document_path": "docs/cloud/eula.md",
            "records": [],
        },
        "stripe_settings": {
            "mode": "test",
            "test_publishable_key": "",
            "test_secret_configured": False,
            "live_publishable_key": "",
            "live_secret_configured": False,
            "webhook_configured": False,
        },
        "cloud_authorization": {
            "enabled": False,
            "gateway_url": "",
            "environment_id": None,
            "runtime_lease_id": None,
            "session_token": None,
            "runtime_access_token": None,
            "runtime_access_token_expires_at": None,
            "last_sync_at": None,
            "last_heartbeat_at": None,
            "last_error": None,
        },
        "waiting_list": [],
        "notification_events": [],
    }


def _refresh_expiration_state(state: dict[str, Any]) -> dict[str, Any]:
    return _refresh_expiration_state_with_anchor(state)


def _license_onboarding_reason(state: Mapping[str, Any]) -> str | None:
    """Project an activation failure into one user-actionable reason."""

    if not bool(state.get("activation_required")):
        return None

    subscription = state.get("subscription")
    subscription_payload = subscription if isinstance(subscription, Mapping) else {}
    subscription_status = str(subscription_payload.get("status") or "").strip().lower()
    trial_ends_at = _parse_dt(subscription_payload.get("trial_ends_at"))
    if (
        subscription_status == "trialing"
        and trial_ends_at is not None
        and _utc_now() >= trial_ends_at
    ):
        return ONBOARDING_REASON_TRIAL_ENDED

    cloud_authorization = state.get("cloud_authorization")
    cloud_authorization_payload = (
        cloud_authorization if isinstance(cloud_authorization, Mapping) else {}
    )
    has_cloud_binding = bool(
        state.get("environment_id")
        or isinstance(state.get("runtime_lease"), Mapping)
        or cloud_authorization_payload.get("enabled")
        or cloud_authorization_payload.get("environment_id")
    )
    license_state = str(state.get("license_state") or "").strip().lower()
    if has_cloud_binding or license_state in {"expired_hard", "revoked"}:
        return ONBOARDING_REASON_MEMBERSHIP_EXPIRED

    return ONBOARDING_REASON_CLOUD_MEMBERSHIP_UNBOUND


def _refresh_expiration_state_with_anchor(
    state: dict[str, Any],
    *,
    install_anchor: Mapping[str, Any] | None = None,
    require_remote_install_anchor: bool = False,
) -> dict[str, Any]:
    lease = state.get("runtime_lease")
    if not isinstance(lease, Mapping):
        if str(state.get("license_state") or "unbound") == "active":
            state["activation_required"] = False
            return state
        now = _utc_now()
        installed_at = _parse_dt((install_anchor or {}).get("installed_at"))
        grace_expires_at = _parse_dt((install_anchor or {}).get("binding_grace_expires_at"))
        if installed_at is None and not require_remote_install_anchor:
            installed_at = _parse_dt(state.get("installed_at"))
        if grace_expires_at is None and not require_remote_install_anchor:
            grace_expires_at = _parse_dt(state.get("binding_grace_expires_at"))
        if installed_at is None and grace_expires_at is not None:
            installed_at = grace_expires_at - timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)
        if installed_at is None and grace_expires_at is None and not require_remote_install_anchor:
            installed_at = _parse_dt(state.get("updated_at")) or now
        if installed_at is not None:
            state["installed_at"] = installed_at.isoformat()
        else:
            state["installed_at"] = None
        if grace_expires_at is None and installed_at is not None:
            grace_expires_at = installed_at + timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)
        if grace_expires_at is not None:
            state["binding_grace_expires_at"] = grace_expires_at.isoformat()
        else:
            state["binding_grace_expires_at"] = None
        subscription = dict(state.get("subscription") or {})
        if (
            grace_expires_at is not None
            and str(subscription.get("status") or "trialing") == "trialing"
            and not subscription.get("current_period_end")
        ):
            subscription["trial_ends_at"] = grace_expires_at.isoformat()
            state["subscription"] = subscription
        elif str(subscription.get("status") or "trialing") == "trialing":
            subscription["trial_ends_at"] = None
            state["subscription"] = subscription
        if require_remote_install_anchor and grace_expires_at is None:
            state["activation_required"] = True
            return state
        if grace_expires_at is None:
            state["activation_required"] = False
            return state
        state["activation_required"] = now > grace_expires_at
        return state
    now = _utc_now()
    expires_at = _parse_dt(lease.get("expires_at"))
    hard_deadline = _parse_dt(lease.get("offline_hard_deadline_at"))
    current = str(state.get("license_state") or "unbound")
    if current == "revoked":
        state["activation_required"] = True
        return state
    if hard_deadline and now > hard_deadline:
        state["license_state"] = "expired_hard"
        state["activation_required"] = True
        return state
    if expires_at and now > expires_at:
        state["license_state"] = "grace_offline"
        # A short-lived online lease expiring does not invalidate the binding.
        # Keep the runtime usable until the cloud-issued offline hard deadline;
        # the monitor will renew it as soon as connectivity returns.
        state["activation_required"] = False
        return state
    if current in {"active", "trialing"}:
        state["activation_required"] = False
    return state


def _infer_legacy_installed_at(payload: Mapping[str, Any]) -> datetime | None:
    installed_at = _parse_dt(payload.get("installed_at"))
    if installed_at is not None:
        return installed_at

    binding_grace_expires_at = _parse_dt(payload.get("binding_grace_expires_at"))
    if binding_grace_expires_at is not None:
        return binding_grace_expires_at - timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)

    activation_sessions = payload.get("activation_sessions")
    if isinstance(activation_sessions, Mapping):
        session_times: list[datetime] = []
        for raw_session in activation_sessions.values():
            if not isinstance(raw_session, Mapping):
                continue
            for key in ("created_at", "checkout_completed_at", "completed_at"):
                value = _parse_dt(raw_session.get(key))
                if value is not None:
                    session_times.append(value)
        if session_times:
            return min(session_times)

    for key in ("updated_at", "last_online_at"):
        value = _parse_dt(payload.get(key))
        if value is not None:
            return value

    subscription = payload.get("subscription")
    if isinstance(subscription, Mapping):
        trial_ends_at = _parse_dt(subscription.get("trial_ends_at"))
        if trial_ends_at is not None:
            return trial_ends_at - timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)

    return None


def _positive_float_from_env(name: str, default: float) -> float:
    """Read a positive timeout/cache value without allowing an unsafe zero."""

    raw_value = str(os.getenv(name) or "").strip()
    if not raw_value:
        return default
    try:
        value = float(raw_value)
    except ValueError:
        return default
    return value if value > 0 else default


def _local_license_memory_cache_ttl_seconds() -> float:
    return _positive_float_from_env(
        "LOCAL_LICENSE_MEMORY_CACHE_TTL_SECONDS",
        DEFAULT_LOCAL_LICENSE_MEMORY_CACHE_TTL_SECONDS,
    )


def _local_license_redis_timeout_seconds(name: str) -> float:
    return _positive_float_from_env(
        name,
        DEFAULT_LOCAL_LICENSE_REDIS_SOCKET_TIMEOUT_SECONDS,
    )


def _usable_runtime_access_token(cloud_authorization: Mapping[str, Any]) -> str | None:
    """Return the runtime credential only while its recorded expiry is valid.

    A local binding keeps both a Cloud user session and a runtime access token.
    The latter is short lived and must never override the session once expired:
    doing so turns a recoverable lease refresh into a rejected cloud request.
    Older bindings without an expiry retain their existing runtime-token
    behaviour until the cloud platform can issue a refreshed credential.
    """

    token = str(cloud_authorization.get("runtime_access_token") or "").strip()
    if not token:
        return None
    expires_at = _parse_dt(cloud_authorization.get("runtime_access_token_expires_at"))
    if expires_at is not None and expires_at <= _utc_now():
        return None
    return token


@dataclass(slots=True)
class LocalLicenseManager:
    path: Path | None = None
    _lock: RLock = field(init=False, repr=False)
    _cached_state: dict[str, Any] | None = field(init=False, default=None, repr=False)
    _cached_mtime_ns: int | None = field(init=False, default=None, repr=False)
    _cached_at_monotonic: float | None = field(init=False, default=None, repr=False)
    _boot_install_anchor: dict[str, Any] | None = field(
        init=False,
        default=None,
        repr=False,
    )
    _redis_client: Any | None = field(init=False, default=None, repr=False)
    _redis_key: str | None = field(init=False, default=None, repr=False)

    def __post_init__(self) -> None:
        if self.path is not None:
            self.path = self.path.expanduser()
        else:
            redis_url = str(os.getenv("REDIS_URL") or "").strip()
            if not redis_url:
                raise RuntimeError("REDIS_URL is required for local license state")
            if redis is None:
                raise RuntimeError("redis dependency is required for local license state")
            self._redis_client = redis.Redis.from_url(
                redis_url,
                decode_responses=True,
                socket_timeout=_local_license_redis_timeout_seconds(
                    "LOCAL_LICENSE_REDIS_SOCKET_TIMEOUT_SECONDS"
                ),
                socket_connect_timeout=_local_license_redis_timeout_seconds(
                    "LOCAL_LICENSE_REDIS_CONNECT_TIMEOUT_SECONDS"
                ),
            )
            key_suffix = str(os.getenv("LOCAL_LICENSE_REDIS_KEY") or "").strip()
            if not key_suffix:
                key_suffix = platform.node().strip().lower() or "unknown-host"
            self._redis_key = f"{LOCAL_LICENSE_REDIS_KEY_PREFIX}:{key_suffix}"
        self._lock = RLock()
        self._cached_state = None
        self._cached_mtime_ns = None
        self._cached_at_monotonic = None
        self._boot_install_anchor = None

    @classmethod
    def default(cls) -> "LocalLicenseManager":
        # Production authorization is Redis-only. File-backed managers remain
        # available only when a caller explicitly supplies a test fixture path.
        return cls()

    def _read_redis_state_unlocked(self) -> dict[str, Any] | None:
        if self._redis_client is None or not self._redis_key:
            return None
        raw = self._redis_client.get(self._redis_key)
        if not raw:
            return None
        try:
            payload = json.loads(str(raw))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("local license Redis state is invalid") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("local license Redis state is invalid")
        return payload

    def _migrate_file_state_to_redis_unlocked(self) -> dict[str, Any] | None:
        """One-time migration; remove local credentials only after Redis writes."""

        if self._redis_client is None:
            return None
        state_path = default_license_state_path()
        _migrate_legacy_license_artifact(state_path)
        _migrate_legacy_license_artifact(default_install_secret_path(), secret=True)
        if not state_path.exists():
            return None
        try:
            payload = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("cannot migrate local license state to Redis") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("cannot migrate local license state to Redis")
        secret_path = default_install_secret_path()
        try:
            install_secret = secret_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise RuntimeError("cannot migrate local license installation secret to Redis") from exc
        if not install_secret:
            raise RuntimeError("cannot migrate empty local license installation secret")
        state = _default_state(install_secret=install_secret)
        state.update(payload)
        state["install_secret"] = install_secret
        self._write_state_unlocked(state)
        # The successful Redis write is the commit point: no credential file is
        # retained afterwards, and there is intentionally no file fallback.
        state_path.unlink(missing_ok=True)
        secret_path.unlink(missing_ok=True)
        _legacy_license_state_path().unlink(missing_ok=True)
        _legacy_install_secret_path().unlink(missing_ok=True)
        return state

    def load_state(self) -> dict[str, Any]:
        with self._lock:
            if self._redis_client is not None:
                if self._redis_cache_is_fresh_unlocked():
                    return self._refresh_cached_state_unlocked()
                payload = self._read_redis_state_unlocked()
                if payload is None:
                    payload = self._migrate_file_state_to_redis_unlocked()
                if payload is None:
                    # Do not derive identity from a file in Redis-only mode.
                    install_secret = secrets.token_hex(32)
                    payload = _default_state(install_secret=install_secret)
                    payload["install_secret"] = install_secret
                    self._write_state_unlocked(payload)
                install_secret = str(payload.get("install_secret") or "").strip()
                if not install_secret:
                    raise RuntimeError("local license Redis state is missing installation secret")
                state = _default_state(install_secret=install_secret)
                state.update(payload)
                state["allowed_services"] = _expand_allowed_services(list(state.get("allowed_services") or []))
                state["available_plans"] = build_plan_catalog(state.get("plan_overrides"))
                state["service_policies"] = _service_policies(list(state.get("allowed_services") or []))
                self._cache_state_unlocked(state)
                return _refresh_expiration_state_with_anchor(
                    state,
                    install_anchor=self._boot_install_anchor,
                    require_remote_install_anchor=self._requires_remote_install_anchor(state),
                )
            _migrate_legacy_license_artifact(self.path)
            try:
                current_mtime_ns = self.path.stat().st_mtime_ns
            except FileNotFoundError:
                current_mtime_ns = None
            if (
                self._cached_state is not None
                and self._cached_mtime_ns == current_mtime_ns
            ):
                cached = dict(self._cached_state)
                return _refresh_expiration_state_with_anchor(
                    cached,
                    install_anchor=self._boot_install_anchor,
                    require_remote_install_anchor=self._requires_remote_install_anchor(cached),
                )
            if not self.path.exists():
                state = _default_state()
                self._write_state_unlocked(state)
                self._cache_state_unlocked(state)
                return _refresh_expiration_state_with_anchor(
                    state,
                    install_anchor=self._boot_install_anchor,
                    require_remote_install_anchor=self._requires_remote_install_anchor(state),
                )
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                payload = _default_state()
                self._write_state_unlocked(payload)
                self._cache_state_unlocked(payload)
                return _refresh_expiration_state_with_anchor(
                    payload,
                    install_anchor=self._boot_install_anchor,
                    require_remote_install_anchor=self._requires_remote_install_anchor(payload),
                )
            if not isinstance(payload, dict):
                payload = _default_state()
                self._write_state_unlocked(payload)
                self._cache_state_unlocked(payload)
                return _refresh_expiration_state_with_anchor(
                    payload,
                    install_anchor=self._boot_install_anchor,
                    require_remote_install_anchor=self._requires_remote_install_anchor(payload),
                )
            state = _default_state()
            state.update(payload)
            legacy_installed_at = _infer_legacy_installed_at(payload)
            if legacy_installed_at is not None:
                if _parse_dt(payload.get("installed_at")) is None:
                    state["installed_at"] = legacy_installed_at.isoformat()
                if _parse_dt(payload.get("binding_grace_expires_at")) is None:
                    state["binding_grace_expires_at"] = (
                        legacy_installed_at + timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)
                    ).isoformat()
            state["allowed_services"] = _expand_allowed_services(
                list(state.get("allowed_services") or [])
            )
            state["available_plans"] = build_plan_catalog(state.get("plan_overrides"))
            state["service_policies"] = _service_policies(
                list(state.get("allowed_services") or [])
            )
            self._cache_state_unlocked(state)
            return _refresh_expiration_state_with_anchor(
                state,
                install_anchor=self._boot_install_anchor,
                require_remote_install_anchor=self._requires_remote_install_anchor(state),
            )

    def save_state(self, state: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            mutable = dict(state)
            mutable["updated_at"] = _utc_now().isoformat()
            mutable["allowed_services"] = _expand_allowed_services(
                list(mutable.get("allowed_services") or [])
            )
            mutable["available_plans"] = build_plan_catalog(mutable.get("plan_overrides"))
            mutable["service_policies"] = _service_policies(
                list(mutable.get("allowed_services") or [])
            )
            mutable = _refresh_expiration_state_with_anchor(
                mutable,
                install_anchor=self._boot_install_anchor,
                require_remote_install_anchor=self._requires_remote_install_anchor(mutable),
            )
            persisted = self._state_for_persistence(mutable)
            self._write_state_unlocked(persisted)
            self._cache_state_unlocked(persisted)
            return mutable

    def _write_state_unlocked(self, state: Mapping[str, Any]) -> None:
        if self._redis_client is not None:
            if not self._redis_key:
                raise RuntimeError("local license Redis key is not configured")
            self._redis_client.set(self._redis_key, json.dumps(dict(state), ensure_ascii=False))
            return
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    def _state_for_persistence(self, state: Mapping[str, Any]) -> dict[str, Any]:
        persisted = dict(state)
        persisted.pop("installed_at", None)
        persisted.pop("binding_grace_expires_at", None)
        if not isinstance(persisted.get("runtime_lease"), Mapping):
            subscription = dict(persisted.get("subscription") or {})
            if str(subscription.get("status") or "trialing") == "trialing":
                subscription["trial_ends_at"] = None
                persisted["subscription"] = subscription
        return persisted

    def _cache_state_unlocked(self, state: Mapping[str, Any]) -> None:
        self._cached_state = dict(state)
        self._cached_at_monotonic = time.monotonic()
        if self._redis_client is not None:
            self._cached_mtime_ns = None
            return
        assert self.path is not None
        try:
            self._cached_mtime_ns = self.path.stat().st_mtime_ns
        except FileNotFoundError:
            self._cached_mtime_ns = None

    def _redis_cache_is_fresh_unlocked(self) -> bool:
        """Return whether the short-lived in-process Redis read cache is valid."""

        if self._cached_state is None or self._cached_at_monotonic is None:
            return False
        return time.monotonic() - self._cached_at_monotonic < _local_license_memory_cache_ttl_seconds()

    def _refresh_cached_state_unlocked(self) -> dict[str, Any]:
        assert self._cached_state is not None
        cached = dict(self._cached_state)
        return _refresh_expiration_state_with_anchor(
            cached,
            install_anchor=self._boot_install_anchor,
            require_remote_install_anchor=self._requires_remote_install_anchor(cached),
        )

    def _cloud_request(
        self,
        method: str,
        path: str,
        *,
        base_url: str,
        session_token: str | None = None,
        runtime_access_token: str | None = None,
        json_payload: Mapping[str, Any] | None = None,
        require_session_token: bool = True,
    ) -> dict[str, Any]:
        if require_session_token and not session_token and not runtime_access_token:
            raise PermissionError("cloud_session_token_required")
        body = None
        headers = {"content-type": "application/json"}
        if runtime_access_token:
            headers["Authorization"] = f"Bearer {runtime_access_token}"
        elif session_token:
            headers["cookie"] = f"{default_cloud_session_cookie_name()}={session_token}"
        if json_payload is not None:
            body = json.dumps(json_payload).encode("utf-8")
        request = urllib.request.Request(
            f"{base_url.rstrip('/')}{path}",
            data=body,
            headers=headers,
            method=method.upper(),
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                payload = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise PermissionError(f"cloud_request_failed:{exc.code}:{detail}") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(f"cloud_request_failed:{exc.reason}") from exc
        if not payload:
            return {}
        parsed = json.loads(payload)
        if not isinstance(parsed, dict):
            raise ValueError("cloud_response_not_object")
        return parsed

    def _requires_remote_install_anchor(self, state: Mapping[str, Any]) -> bool:
        return cloud_license_sync_enabled() and not isinstance(state.get("runtime_lease"), Mapping)

    def set_boot_install_anchor(self, install_anchor: Mapping[str, Any] | None) -> None:
        with self._lock:
            if install_anchor is None:
                self._boot_install_anchor = None
                return
            installed_at = _parse_dt(install_anchor.get("installed_at"))
            grace_expires_at = _parse_dt(install_anchor.get("binding_grace_expires_at"))
            if installed_at is None and grace_expires_at is not None:
                installed_at = grace_expires_at - timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)
            if grace_expires_at is None and installed_at is not None:
                grace_expires_at = installed_at + timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)
            self._boot_install_anchor = {
                "install_id": str(install_anchor.get("install_id") or ""),
                "installed_at": _isoformat(installed_at),
                "binding_grace_expires_at": _isoformat(grace_expires_at),
                "source": str(install_anchor.get("source") or "cloud"),
            }

    def clear_boot_install_anchor(self) -> None:
        self.set_boot_install_anchor(None)

    def get_boot_install_anchor(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._boot_install_anchor) if self._boot_install_anchor is not None else None

    def sync_install_anchor_with_cloud(
        self,
        *,
        base_url: str | None = None,
    ) -> dict[str, Any]:
        state = self.load_state()
        resolved_base_url = (base_url or default_cloud_gateway_url()).rstrip("/")
        install_id = str(state.get("install_id") or "").strip()
        fingerprint = str(
            state.get("machine_fingerprint_hash") or compute_machine_fingerprint()
        ).strip()
        if not install_id:
            raise ValueError("install_id_missing")
        if not fingerprint:
            raise ValueError("machine_fingerprint_missing")
        response = self._cloud_request(
            "POST",
            DEFAULT_LOCAL_INSTALLATION_BOOTSTRAP_PATH,
            base_url=resolved_base_url,
            session_token=None,
            json_payload={
                "installId": install_id,
                "fingerprint": fingerprint,
                "name": platform.node().strip() or f"Local {install_id}",
                "metadata": {
                    "origin": "local_backend",
                },
            },
            require_session_token=False,
        )
        installation = response.get("installation")
        if not isinstance(installation, Mapping):
            raise ValueError("cloud_installation_missing")
        installed_at = _parse_dt(
            installation.get("createdAt")
            or installation.get("created_at")
            or installation.get("installedAt")
            or installation.get("installed_at")
        )
        if installed_at is None:
            raise ValueError("cloud_installation_created_at_missing")
        install_anchor = {
            "install_id": install_id,
            "installed_at": installed_at.isoformat(),
            "binding_grace_expires_at": (
                installed_at + timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)
            ).isoformat(),
            "source": "cloud_installation_bootstrap",
        }
        self.set_boot_install_anchor(install_anchor)
        return dict(self._boot_install_anchor or install_anchor)

    def create_cloud_local_bind_request(
        self,
        *,
        base_url: str | None = None,
        local_origin: str,
    ) -> dict[str, Any]:
        """Create a one-time Cloud Studio binding request for this runtime.

        The local backend, rather than a browser, contacts the Gateway so a
        container-only Gateway hostname is never exposed to the browser.
        """
        state = self.load_state()
        install_id = str(state.get("install_id") or "").strip()
        fingerprint = str(
            state.get("machine_fingerprint_hash") or compute_machine_fingerprint()
        ).strip()
        if not install_id:
            raise ValueError("install_id_missing")
        if not fingerprint:
            raise ValueError("machine_fingerprint_missing")
        origin = str(local_origin or "").strip()
        if not origin:
            raise ValueError("local_origin_missing")
        return self._cloud_request(
            "POST",
            "/cloud/local-bind-requests",
            base_url=(base_url or default_cloud_gateway_url()).rstrip("/"),
            json_payload={
                "fingerprint": fingerprint,
                "installId": install_id,
                "name": platform.node().strip() or f"Local {install_id}",
                "metadata": {"localOrigin": origin},
            },
            require_session_token=False,
        )

    def install_anchor_cache_key(self, *, boot_id: str, install_id: str | None = None) -> str:
        resolved_install_id = install_id or str(self.load_state().get("install_id") or "").strip() or "unknown"
        return f"license:boot-install-anchor:{boot_id}:{resolved_install_id}"

    def runtime_state_cache_key(self, *, fingerprint: str | None = None) -> str:
        resolved_fingerprint = fingerprint or str(
            self.load_state().get("machine_fingerprint_hash") or ""
        ).strip()
        return f"{RUNTIME_STATE_CACHE_PREFIX}:{resolved_fingerprint or 'unknown'}"

    async def cache_runtime_state(self, redis_client: Any) -> bool:
        """Refresh the Redis lease cache after a successful cloud state update.

        Redis is deliberately a cache, not the only copy of the binding. Its TTL
        is refreshed as a sliding one-hour window whenever the lease is refreshed,
        but never exceeds the cloud-issued offline hard deadline. It contains only
        watchdog-relevant entitlement fields (never session/runtime tokens).
        """

        state = self.load_state()
        runtime_lease = state.get("runtime_lease")
        if not isinstance(runtime_lease, Mapping):
            return False
        offline_deadline = _parse_dt(runtime_lease.get("offline_hard_deadline_at"))
        if offline_deadline is None:
            return False
        ttl_seconds = min(
            RUNTIME_STATE_CACHE_TTL_SECONDS,
            int((offline_deadline - _utc_now()).total_seconds()),
        )
        if ttl_seconds <= 0:
            return False
        payload = {
            "install_id": state.get("install_id"),
            "machine_fingerprint_hash": state.get("machine_fingerprint_hash"),
            "environment_id": state.get("environment_id"),
            "license_state": state.get("license_state"),
            "activation_required": bool(state.get("activation_required")),
            "allowed_services": list(state.get("allowed_services") or []),
            "runtime_lease_id": runtime_lease.get("cloud_lease_id"),
            "is_admin": bool(runtime_lease.get("is_admin") is True),
            "user_id": runtime_lease.get("user_id"),
            "tenant_id": runtime_lease.get("tenant_id"),
            "plan_code": runtime_lease.get("plan_code"),
            "entitlements": dict(runtime_lease.get("entitlements") or {}),
            "expires_at": runtime_lease.get("expires_at"),
            "offline_hard_deadline_at": runtime_lease.get("offline_hard_deadline_at"),
            "cached_at": _utc_now().isoformat(),
        }
        await redis_client.set(
            self.runtime_state_cache_key(
                fingerprint=str(state.get("machine_fingerprint_hash") or "") or None
            ),
            json.dumps(payload, ensure_ascii=False),
            ex=ttl_seconds,
        )
        return True

    async def restore_runtime_state_from_cache(self, redis_client: Any) -> bool:
        """Recover a missing local state file from a still-valid Redis lease cache."""

        state = self.load_state()
        if (
            str(state.get("license_state") or "").strip().lower() not in {"trialing", "unbound"}
            or state.get("activation_required")
            or isinstance(state.get("runtime_lease"), Mapping)
        ):
            return False
        fingerprint = str(state.get("machine_fingerprint_hash") or "").strip()
        if not fingerprint:
            return False
        raw_payload = await redis_client.get(self.runtime_state_cache_key(fingerprint=fingerprint))
        if isinstance(raw_payload, bytes):
            raw_payload = raw_payload.decode("utf-8")
        try:
            payload = json.loads(str(raw_payload or ""))
        except (TypeError, ValueError):
            return False
        if not isinstance(payload, Mapping) or payload.get("machine_fingerprint_hash") != fingerprint:
            return False
        offline_deadline = _parse_dt(payload.get("offline_hard_deadline_at"))
        if offline_deadline is None or offline_deadline <= _utc_now():
            return False
        recovered = dict(state)
        recovered.update(
            {
                "install_id": str(payload.get("install_id") or state.get("install_id") or ""),
                "environment_id": payload.get("environment_id"),
                "license_state": str(payload.get("license_state") or "active"),
                "activation_required": bool(payload.get("activation_required")),
                "allowed_services": list(payload.get("allowed_services") or []),
                "runtime_lease": {
                    "cloud_lease_id": payload.get("runtime_lease_id"),
                    "is_admin": bool(payload.get("is_admin") is True),
                    "user_id": payload.get("user_id"),
                    "tenant_id": payload.get("tenant_id"),
                    "plan_code": payload.get("plan_code"),
                    "entitlements": dict(payload.get("entitlements") or {}),
                    "expires_at": payload.get("expires_at"),
                    "offline_hard_deadline_at": payload.get("offline_hard_deadline_at"),
                },
            }
        )
        self.save_state(recovered)
        return True

    async def cache_boot_install_anchor(
        self,
        redis_client: Any,
        *,
        boot_id: str,
        boot_started_at: datetime | None = None,
    ) -> bool:
        install_anchor = self.get_boot_install_anchor()
        if install_anchor is None:
            return False
        grace_expires_at = _parse_dt(install_anchor.get("binding_grace_expires_at"))
        now = _utc_now()
        ttl_candidates = [DEFAULT_OFFLINE_GRACE_HOURS * 3600]
        if grace_expires_at is not None:
            ttl_candidates.append(max(1, int((grace_expires_at - now).total_seconds())))
        if boot_started_at is not None:
            ttl_candidates.append(
                max(
                    1,
                    int(
                        (
                            boot_started_at
                            + timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)
                            - now
                        ).total_seconds()
                    ),
                )
            )
        ttl_seconds = max(1, min(ttl_candidates))
        await redis_client.set(
            self.install_anchor_cache_key(
                boot_id=boot_id,
                install_id=str(install_anchor.get("install_id") or "") or None,
            ),
            json.dumps(install_anchor, ensure_ascii=False),
            ex=ttl_seconds,
        )
        return True

    def _apply_cloud_runtime_lease(
        self,
        state: Mapping[str, Any],
        *,
        base_url: str,
        session_token: str | None = None,
        runtime_access_token: str | None = None,
        runtime_access_token_expires_at: str | None = None,
        environment: Mapping[str, Any],
        lease: Mapping[str, Any],
        operation: str,
    ) -> dict[str, Any]:
        mutable = dict(state)
        local_lease = _cloud_runtime_lease_to_local(
            state=mutable,
            environment=environment,
            lease=lease,
        )
        allowed_services = list(local_lease.get("allowed_services") or [])
        mutable["environment_id"] = local_lease["sub"]
        mutable["runtime_lease"] = local_lease
        mutable["allowed_services"] = allowed_services
        mutable["license_state"] = "active"
        mutable["activation_required"] = False
        mutable["last_online_at"] = _utc_now().isoformat()
        mutable["cloud_authorization"] = {
            "enabled": True,
            "gateway_url": base_url,
            "environment_id": local_lease["sub"],
            "runtime_lease_id": local_lease["cloud_lease_id"],
            "session_token": session_token
            if session_token is not None
            else dict(mutable.get("cloud_authorization") or {}).get("session_token"),
            "runtime_access_token": runtime_access_token
            if runtime_access_token is not None
            else dict(mutable.get("cloud_authorization") or {}).get("runtime_access_token"),
            "runtime_access_token_expires_at": runtime_access_token_expires_at
            if runtime_access_token_expires_at is not None
            else dict(mutable.get("cloud_authorization") or {}).get("runtime_access_token_expires_at"),
            "last_sync_at": _utc_now().isoformat(),
            "last_heartbeat_at": local_lease.get("last_heartbeat_at"),
            "last_operation": operation,
            "last_error": None,
        }
        self.save_state(mutable)
        return self.snapshot()

    def _mark_cloud_binding_inactive(
        self,
        state: Mapping[str, Any],
        *,
        reason: str,
    ) -> dict[str, Any]:
        mutable = dict(state)
        cloud_authorization = dict(mutable.get("cloud_authorization") or {})
        mutable["license_state"] = "revoked"
        mutable["activation_required"] = True
        mutable["allowed_services"] = []
        mutable["runtime_lease"] = None
        cloud_authorization["last_error"] = reason
        cloud_authorization["last_revalidated_at"] = _utc_now().isoformat()
        mutable["cloud_authorization"] = cloud_authorization
        self.save_state(mutable)
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        state = self.load_state()
        state.pop("install_secret", None)
        state["onboarding_reason"] = _license_onboarding_reason(state)
        cloud_authorization = dict(state.get("cloud_authorization") or {})
        if cloud_authorization.get("session_token"):
            cloud_authorization["session_token"] = None
            cloud_authorization["session_token_present"] = True
        if cloud_authorization.get("runtime_access_token"):
            cloud_authorization["runtime_access_token"] = None
            cloud_authorization["runtime_access_token_present"] = True
        if cloud_authorization.get("session_token_present") or cloud_authorization.get("runtime_access_token_present"):
            state["cloud_authorization"] = cloud_authorization
        return state

    def cloud_authorization_context(self) -> dict[str, Any]:
        state = self.load_state()
        authorization = state.get("cloud_authorization")
        cloud_authorization = authorization if isinstance(authorization, Mapping) else {}
        gateway_url = str(
            cloud_authorization.get("gateway_url") or default_cloud_gateway_url()
        ).strip().rstrip("/")
        session_token = str(
            cloud_authorization.get("session_token") or default_cloud_session_token()
        ).strip()
        runtime_access_token = _usable_runtime_access_token(cloud_authorization)
        headers: dict[str, str] = {}
        if runtime_access_token:
            headers["Authorization"] = f"Bearer {runtime_access_token}"
        elif session_token:
            headers["cookie"] = build_cloud_session_cookie_header(session_token)
        return {
            "enabled": bool(cloud_authorization.get("enabled")),
            "gateway_url": gateway_url,
            "session_token": session_token,
            "runtime_access_token": runtime_access_token,
            "runtime_access_token_expires_at": cloud_authorization.get("runtime_access_token_expires_at"),
            "headers": headers,
            "environment_id": cloud_authorization.get("environment_id"),
            "runtime_lease_id": cloud_authorization.get("runtime_lease_id"),
        }

    def is_service_allowed(
        self,
        service_name: str,
        *,
        purpose: Literal["runtime", "registration"] = "runtime",
    ) -> bool:
        state = self.load_state()
        license_state = str(state.get("license_state") or "unbound")
        normalized_service = normalize_service_name(service_name)
        bootstrap_allowed = {
            normalize_service_name(str(item)) for item in BOOTSTRAP_ALLOWED_SERVICES
        }
        if license_state in {"expired_hard", "revoked"}:
            return purpose == "runtime" and normalized_service in bootstrap_allowed
        if purpose == "registration":
            return True
        if state.get("activation_required") and not isinstance(state.get("runtime_lease"), Mapping):
            return normalized_service in bootstrap_allowed
        allowed = {
            normalize_service_name(str(item)) for item in state.get("allowed_services") or []
        }
        return normalized_service in allowed

    def should_force_shutdown(self) -> bool:
        state = self.load_state()
        return str(state.get("license_state") or "") in {"expired_hard", "revoked"}

    def is_eula_accepted(self, username: str | None) -> bool:
        if not username:
            return False
        state = self.load_state()
        eula = state.get("eula") or {}
        version = str(eula.get("current_version") or DEFAULT_EULA_VERSION)
        records = eula.get("records") or []
        for item in records:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("username") or "") == username and str(item.get("version") or "") == version:
                return True
        return False

    def get_current_eula(self) -> dict[str, Any]:
        state = self.load_state()
        eula = dict(state.get("eula") or {})
        document_path = (_project_root() / str(eula.get("document_path") or "docs/cloud/eula.md")).resolve()
        content = ""
        if document_path.exists():
            content = document_path.read_text(encoding="utf-8")
        return {
            "version": str(eula.get("current_version") or DEFAULT_EULA_VERSION),
            "document_path": str(document_path),
            "content": content,
        }

    def accept_eula(
        self,
        *,
        username: str,
        agreed: bool,
        ip: str | None,
        user_agent: str | None,
    ) -> dict[str, Any]:
        if not agreed:
            raise ValueError("EULA acceptance is required")
        state = self.load_state()
        eula = dict(state.get("eula") or {})
        version = str(eula.get("current_version") or DEFAULT_EULA_VERSION)
        records = [
            item
            for item in (eula.get("records") or [])
            if not (
                isinstance(item, Mapping)
                and str(item.get("username") or "") == username
                and str(item.get("version") or "") == version
            )
        ]
        records.append(
            {
                "id": f"eula_{uuid4().hex[:12]}",
                "username": username,
                "version": version,
                "agreed_at": _utc_now().isoformat(),
                "ip": ip or "",
                "user_agent": user_agent or "",
            }
        )
        eula["records"] = records
        state["eula"] = eula
        self.save_state(state)
        return self.get_current_eula()

    def start_onboarding(
        self,
        *,
        plan_code: str | None,
        billing_interval: str | None,
        return_url: str | None,
    ) -> dict[str, Any]:
        state = self.load_state()
        session_id = f"act_{uuid4().hex[:16]}"
        selected_interval = (
            "yearly" if (billing_interval or "").strip().lower() == "yearly" else "monthly"
        )
        selected_plan = _plan_by_code(plan_code)
        sessions = dict(state.get("activation_sessions") or {})
        sessions[session_id] = {
            "id": session_id,
            "selected_plan_code": selected_plan["code"],
            "selected_billing_interval": selected_interval,
            "status": "pending",
            "return_url": return_url or "/onboarding",
            "created_at": _utc_now().isoformat(),
            "expires_at": (_utc_now() + timedelta(hours=1)).isoformat(),
        }
        state["activation_sessions"] = sessions
        state["activation_session_id"] = session_id
        self.save_state(state)
        return sessions[session_id]

    def get_onboarding_session(self, session_id: str) -> dict[str, Any] | None:
        state = self.load_state()
        sessions = state.get("activation_sessions") or {}
        payload = sessions.get(session_id)
        if isinstance(payload, Mapping):
            return dict(payload)
        return None

    def apply_subscription(
        self,
        *,
        session_id: str | None,
        plan_code: str | None,
        billing_interval: str | None,
        use_trial: bool,
    ) -> dict[str, Any]:
        state = self.load_state()
        selected_plan = _plan_by_code(plan_code, overrides=state.get("plan_overrides"))
        selected_interval = (
            "yearly" if (billing_interval or "").strip().lower() == "yearly" else "monthly"
        )
        now = _utc_now()
        subscription = dict(state.get("subscription") or {})
        subscription["plan_code"] = selected_plan["code"]
        subscription["billing_interval"] = selected_interval
        subscription["trial_days"] = int(selected_plan.get("default_trial_days") or DEFAULT_TRIAL_DAYS)
        subscription["auto_convert_to_billing_interval"] = selected_interval
        if use_trial:
            trial_end = now + timedelta(days=int(subscription["trial_days"]))
            subscription["status"] = "trialing"
            subscription["trial_ends_at"] = trial_end.isoformat()
            subscription["current_period_end"] = None
        else:
            period_end = now + (
                timedelta(days=365) if selected_interval == "yearly" else timedelta(days=30)
            )
            subscription["status"] = "active"
            subscription["trial_ends_at"] = None
            subscription["current_period_end"] = period_end.isoformat()
        state["subscription"] = subscription
        state["allowed_services"] = list(selected_plan["allowed_services"])
        if session_id:
            sessions = dict(state.get("activation_sessions") or {})
            session_payload = dict(sessions.get(session_id) or {})
            session_payload.update(
                {
                    "id": session_id,
                    "selected_plan_code": selected_plan["code"],
                    "selected_billing_interval": selected_interval,
                    "status": "subscription_ready",
                    "checkout_completed_at": now.isoformat(),
                }
            )
            sessions[session_id] = session_payload
            state["activation_sessions"] = sessions
            state["activation_session_id"] = session_id
        return self.save_state(state)

    def complete_onboarding(self, *, session_id: str | None, username: str | None) -> dict[str, Any]:
        if cloud_license_sync_enabled():
            return self.sync_with_cloud(username=username)
        state = self.load_state()
        now = _utc_now()
        subscription = dict(state.get("subscription") or {})
        plan_code = subscription.get("plan_code") or "pro"
        selected_plan = _plan_by_code(str(plan_code), overrides=state.get("plan_overrides"))
        environment_id = state.get("environment_id") or f"env_{uuid4().hex[:16]}"
        expires_at = now + timedelta(hours=24)
        hard_deadline = expires_at + timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)
        lease = {
            "iss": "ati-local-cloud",
            "aud": "ati-local-runtime",
            "sub": environment_id,
            "user_id": username or "local-user",
            "plan_code": selected_plan["code"],
            "license_status": "active",
            "allowed_services": list(selected_plan["allowed_services"]),
            "machine_fingerprint_hash": state.get("machine_fingerprint_hash"),
            "issued_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "offline_hard_deadline_at": hard_deadline.isoformat(),
            "token_version": 1,
            "jti": f"lease_{uuid4().hex[:16]}",
        }
        state["environment_id"] = environment_id
        state["runtime_lease"] = lease
        state["allowed_services"] = list(selected_plan["allowed_services"])
        state["license_state"] = (
            "trialing" if subscription.get("status") == "trialing" else "active"
        )
        state["activation_required"] = False
        state["last_online_at"] = now.isoformat()
        if session_id:
            sessions = dict(state.get("activation_sessions") or {})
            session_payload = dict(sessions.get(session_id) or {})
            session_payload["status"] = "completed"
            session_payload["completed_at"] = now.isoformat()
            sessions[session_id] = session_payload
            state["activation_sessions"] = sessions
        state["activation_session_id"] = session_id
        return self.save_state(state)

    def sync_with_cloud(
        self,
        *,
        username: str | None = None,
        base_url: str | None = None,
        session_token: str | None = None,
        runtime_access_token: str | None = None,
        runtime_access_token_expires_at: str | None = None,
    ) -> dict[str, Any]:
        resolved_base_url = (base_url or default_cloud_gateway_url()).rstrip("/")
        resolved_token = session_token if session_token is not None else default_cloud_session_token()
        state = self.load_state()
        fingerprint = str(state.get("machine_fingerprint_hash") or compute_machine_fingerprint())
        try:
            environment_response = self._cloud_request(
                "POST",
                "/cloud/me/local-environments",
                base_url=resolved_base_url,
                session_token=resolved_token,
                json_payload={
                    "fingerprint": fingerprint,
                    "name": platform.node().strip() or "Local environment",
                    "metadata": {
                        "installId": state.get("install_id"),
                        "username": username or "",
                    },
                },
            )
            environment = environment_response.get("environment")
            if not isinstance(environment, Mapping):
                raise ValueError("cloud_environment_missing")
            lease_response = self._cloud_request(
                "POST",
                "/cloud/license/runtime-lease",
                base_url=resolved_base_url,
                session_token=resolved_token,
                json_payload={"environmentId": environment.get("id")},
            )
            lease = lease_response.get("lease")
            if not isinstance(lease, Mapping):
                raise ValueError("cloud_lease_missing")
            resolved_runtime_token = str(
                lease_response.get("runtimeToken") or ""
            ).strip() or runtime_access_token
            resolved_runtime_token_expires_at = (
                str(lease_response.get("runtimeTokenExpiresAt") or "").strip()
                or runtime_access_token_expires_at
                or None
            )
            if not resolved_runtime_token:
                token_response = self._cloud_request(
                    "POST",
                    f"/cloud/license/runtime-lease/{lease.get('id')}/access-token",
                    base_url=resolved_base_url,
                    session_token=resolved_token,
                    json_payload={},
                )
                resolved_runtime_token = str(token_response.get("runtimeToken") or "").strip()
                resolved_runtime_token_expires_at = str(
                    token_response.get("runtimeTokenExpiresAt") or ""
                ).strip() or None
            return self._apply_cloud_runtime_lease(
                state,
                base_url=resolved_base_url,
                session_token=resolved_token,
                runtime_access_token=resolved_runtime_token or None,
                runtime_access_token_expires_at=resolved_runtime_token_expires_at,
                environment=environment,
                lease=lease,
                operation="sync",
            )
        except Exception as exc:
            failed = dict(state)
            cloud_authorization = dict(failed.get("cloud_authorization") or {})
            cloud_authorization.update(
                {
                    "enabled": True,
                    "gateway_url": resolved_base_url,
                    "last_error": str(exc),
                    "last_sync_at": _utc_now().isoformat(),
                }
            )
            failed["cloud_authorization"] = cloud_authorization
            self.save_state(failed)
            raise

    def fetch_cloud_account_summary(self) -> dict[str, Any]:
        state = self.load_state()
        cloud_authorization = dict(state.get("cloud_authorization") or {})
        resolved_base_url = str(
            cloud_authorization.get("gateway_url") or default_cloud_gateway_url()
        ).rstrip("/")
        resolved_token = str(
            cloud_authorization.get("session_token") or default_cloud_session_token()
        ).strip()
        runtime_access_token = _usable_runtime_access_token(cloud_authorization)
        auth_kwargs = (
            {"runtime_access_token": runtime_access_token}
            if runtime_access_token
            else {}
        )
        binding_relevant = bool(
            state.get("environment_id")
            or cloud_authorization.get("environment_id")
            or cloud_authorization.get("enabled")
        )
        binding_active = bool(
            cloud_authorization.get("enabled")
            and not state.get("activation_required")
            and str(state.get("license_state") or "")
            not in {"revoked", "expired_hard"}
            and state.get("environment_id")
            and isinstance(state.get("runtime_lease"), Mapping)
        )
        me_response: dict[str, Any] = {}
        credits_response: dict[str, Any] = {}
        if cloud_authorization.get("enabled") and (resolved_token or runtime_access_token):
            try:
                me_response = self._cloud_request(
                    "GET",
                    "/cloud/auth/me",
                    base_url=resolved_base_url,
                    session_token=resolved_token,
                    **auth_kwargs,
                )
                credits_response = self._cloud_request(
                    "GET",
                    "/cloud/me/credits",
                    base_url=resolved_base_url,
                    session_token=resolved_token,
                    **auth_kwargs,
                )
            except PermissionError:
                cloud_authorization["last_error"] = "cloud_account_authorization_failed"
                me_response = {}
                credits_response = {}
        elif binding_relevant:
            cloud_authorization["last_error"] = "cloud_session_token_required"
        user = me_response.get("user") if isinstance(me_response.get("user"), Mapping) else {}
        credits = credits_response if isinstance(credits_response, Mapping) else {}
        return {
            "gateway_url": resolved_base_url,
            "local_environment_binding": {
                "environment_id": state.get("environment_id"),
                "status": "active" if binding_active else "revoked",
                "active": binding_active,
            },
            "license_snapshot": self.snapshot(),
            "user": {
                "id": str(user.get("id") or ""),
                "email": str(user.get("email") or ""),
                "display_name": str(
                    user.get("displayName") or user.get("display_name") or user.get("email") or ""
                ),
            },
            "credits": {
                "balance": int(credits.get("balance") or 0),
                "purchased": int(credits.get("purchased") or 0),
                "spent": int(credits.get("spent") or 0),
            },
        }

    def refresh_cloud_runtime_lease_for_account_summary(self) -> dict[str, Any]:
        """Refresh cloud-backed permissions before returning the account menu.

        The UI requests this asynchronously when the user opens its account
        menu. A heartbeat is intentionally used here: it returns the current
        principal entitlements (including Cloud Admin), then the API route
        rewrites the short-lived Redis cache with the refreshed snapshot.
        """

        state = self.load_state()
        authorization = state.get("cloud_authorization")
        if not isinstance(authorization, Mapping) or not authorization.get("enabled"):
            return self.snapshot()
        if not isinstance(state.get("runtime_lease"), Mapping):
            return self.snapshot()
        return self.heartbeat_runtime_lease()

    def revalidate_cloud_binding(self) -> dict[str, Any]:
        state = self.load_state()
        cloud_authorization = dict(state.get("cloud_authorization") or {})
        environment_id = str(
            state.get("environment_id") or cloud_authorization.get("environment_id") or ""
        ).strip()
        if not cloud_authorization.get("enabled") or not environment_id:
            return self.snapshot()
        resolved_base_url = str(
            cloud_authorization.get("gateway_url") or default_cloud_gateway_url()
        ).rstrip("/")
        resolved_token = str(
            cloud_authorization.get("session_token") or default_cloud_session_token()
        ).strip()
        runtime_access_token = _usable_runtime_access_token(cloud_authorization)
        auth_kwargs = (
            {}
            if resolved_token
            else {"runtime_access_token": runtime_access_token}
            if runtime_access_token
            else {}
        )
        try:
            response = self._cloud_request(
                "GET",
                "/cloud/me/local-environments",
                base_url=resolved_base_url,
                session_token=resolved_token,
                **auth_kwargs,
            )
        except PermissionError as exc:
            detail = str(exc)
            if (
                "cloud_request_failed:403:" not in detail
                and "cloud_request_failed:404:" not in detail
                and "cloud_session_token_required" not in detail
            ):
                raise
            return self._mark_cloud_binding_inactive(
                state,
                reason="cloud_environment_not_active",
            )
        items = response.get("items") if isinstance(response.get("items"), list) else []
        active_environment = next(
            (
                item
                for item in items
                if isinstance(item, Mapping)
                and str(item.get("id") or "").strip() == environment_id
                and str(item.get("status") or "").strip().lower() == "active"
            ),
            None,
        )
        cloud_authorization["last_revalidated_at"] = _utc_now().isoformat()
        if active_environment is None:
            return self._mark_cloud_binding_inactive(
                state,
                reason="cloud_environment_not_active",
            )
        else:
            cloud_authorization["last_error"] = None
        state["cloud_authorization"] = cloud_authorization
        self.save_state(state)
        return self.snapshot()

    def renew_runtime_lease(self) -> dict[str, Any]:
        state = self.load_state()
        cloud_authorization = dict(state.get("cloud_authorization") or {})
        cloud_lease_id = str((state.get("runtime_lease") or {}).get("cloud_lease_id") or "")
        if cloud_license_sync_enabled() and cloud_lease_id:
            resolved_base_url = str(cloud_authorization.get("gateway_url") or default_cloud_gateway_url()).rstrip("/")
            resolved_token = str(cloud_authorization.get("session_token") or default_cloud_session_token())
            runtime_access_token = _usable_runtime_access_token(cloud_authorization)
            auth_kwargs = (
                {"runtime_access_token": runtime_access_token}
                if runtime_access_token
                else {}
            )
            response = self._cloud_request(
                "POST",
                f"/cloud/license/runtime-lease/{cloud_lease_id}/renew",
                base_url=resolved_base_url,
                session_token=resolved_token,
                json_payload={},
                **auth_kwargs,
            )
            lease = response.get("lease")
            if not isinstance(lease, Mapping):
                raise ValueError("cloud_lease_missing")
            environment = {
                "id": state.get("environment_id"),
                "tenantId": (state.get("runtime_lease") or {}).get("tenant_id"),
                "userId": (state.get("runtime_lease") or {}).get("user_id"),
            }
            return self._apply_cloud_runtime_lease(
                state,
                base_url=resolved_base_url,
                session_token=resolved_token,
                runtime_access_token=str(response.get("runtimeToken") or runtime_access_token or "").strip() or None,
                runtime_access_token_expires_at=str(response.get("runtimeTokenExpiresAt") or "").strip()
                or cloud_authorization.get("runtime_access_token_expires_at"),
                environment=environment,
                lease=lease,
                operation="renew",
            )
        if not state.get("environment_id"):
            return state
        subscription = dict(state.get("subscription") or {})
        selected_plan = _plan_by_code(
            str(subscription.get("plan_code") or "pro"),
            overrides=state.get("plan_overrides"),
        )
        now = _utc_now()
        expires_at = now + timedelta(hours=24)
        hard_deadline = expires_at + timedelta(hours=DEFAULT_OFFLINE_GRACE_HOURS)
        lease = {
            **dict(state.get("runtime_lease") or {}),
            "sub": state.get("environment_id"),
            "plan_code": selected_plan["code"],
            "license_status": "active",
            "allowed_services": list(selected_plan["allowed_services"]),
            "issued_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "offline_hard_deadline_at": hard_deadline.isoformat(),
            "jti": f"lease_{uuid4().hex[:16]}",
        }
        state["runtime_lease"] = lease
        state["allowed_services"] = list(selected_plan["allowed_services"])
        state["license_state"] = (
            "trialing" if subscription.get("status") == "trialing" else "active"
        )
        state["activation_required"] = False
        state["last_online_at"] = now.isoformat()
        return self.save_state(state)

    def heartbeat_runtime_lease(self) -> dict[str, Any]:
        state = self.load_state()
        cloud_authorization = dict(state.get("cloud_authorization") or {})
        cloud_lease_id = str((state.get("runtime_lease") or {}).get("cloud_lease_id") or "")
        if cloud_license_sync_enabled() and cloud_lease_id:
            resolved_base_url = str(cloud_authorization.get("gateway_url") or default_cloud_gateway_url()).rstrip("/")
            resolved_token = str(cloud_authorization.get("session_token") or default_cloud_session_token())
            runtime_access_token = _usable_runtime_access_token(cloud_authorization)
            auth_kwargs = (
                {"runtime_access_token": runtime_access_token}
                if runtime_access_token
                else {}
            )
            response = self._cloud_request(
                "POST",
                f"/cloud/license/runtime-lease/{cloud_lease_id}/heartbeat",
                base_url=resolved_base_url,
                session_token=resolved_token,
                json_payload={},
                **auth_kwargs,
            )
            lease = response.get("lease")
            if not isinstance(lease, Mapping):
                raise ValueError("cloud_lease_missing")
            environment = {
                "id": state.get("environment_id"),
                "tenantId": (state.get("runtime_lease") or {}).get("tenant_id"),
                "userId": (state.get("runtime_lease") or {}).get("user_id"),
            }
            return self._apply_cloud_runtime_lease(
                state,
                base_url=resolved_base_url,
                session_token=resolved_token,
                runtime_access_token=runtime_access_token or None,
                runtime_access_token_expires_at=cloud_authorization.get("runtime_access_token_expires_at"),
                environment=environment,
                lease=lease,
                operation="heartbeat",
            )
        return self.renew_runtime_lease()

    def revoke(self) -> dict[str, Any]:
        state = self.load_state()
        state["license_state"] = "revoked"
        state["activation_required"] = True
        state["allowed_services"] = []
        state["runtime_lease"] = None
        return self.save_state(state)

    def join_waiting_list(
        self,
        *,
        email: str,
        requested_plan_code: str | None,
        note: str | None,
    ) -> dict[str, Any]:
        state = self.load_state()
        entries = list(state.get("waiting_list") or [])
        normalized_email = email.strip().lower()
        existing = next(
            (
                item
                for item in entries
                if isinstance(item, Mapping) and str(item.get("email") or "").strip().lower() == normalized_email
            ),
            None,
        )
        if existing:
            return dict(existing)
        entry = {
            "id": f"wait_{uuid4().hex[:12]}",
            "email": normalized_email,
            "requested_plan_code": (requested_plan_code or "pro").strip().lower() or "pro",
            "note": (note or "").strip(),
            "status": "pending",
            "created_at": _utc_now().isoformat(),
            "notified_at": None,
            "notification_channel": "cloudflare_email",
        }
        entries.append(entry)
        state["waiting_list"] = entries
        events = list(state.get("notification_events") or [])
        events.append(
            {
                "id": f"notify_{uuid4().hex[:12]}",
                "type": "waiting_list_joined",
                "channel": "cloudflare_email",
                "recipient": normalized_email,
                "status": "queued",
                "created_at": _utc_now().isoformat(),
            }
        )
        state["notification_events"] = events
        self.save_state(state)
        return entry

    def notify_waiting_list(self, entry_id: str) -> dict[str, Any] | None:
        state = self.load_state()
        entries = list(state.get("waiting_list") or [])
        now = _utc_now().isoformat()
        updated: dict[str, Any] | None = None
        for index, item in enumerate(entries):
            if not isinstance(item, Mapping) or str(item.get("id") or "") != entry_id:
                continue
            next_item = dict(item)
            next_item["status"] = "notified"
            next_item["notified_at"] = now
            entries[index] = next_item
            updated = next_item
            break
        if updated is None:
            return None
        state["waiting_list"] = entries
        events = list(state.get("notification_events") or [])
        events.append(
            {
                "id": f"notify_{uuid4().hex[:12]}",
                "type": "waiting_list_notified",
                "channel": "cloudflare_email",
                "recipient": updated.get("email"),
                "status": "sent",
                "created_at": now,
            }
        )
        state["notification_events"] = events
        self.save_state(state)
        return updated

    def update_stripe_settings(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        state = self.load_state()
        current = dict(state.get("stripe_settings") or {})
        mode = str(payload.get("mode") or current.get("mode") or "test").strip().lower()
        current["mode"] = "live" if mode == "live" else "test"
        for field_name in (
            "test_publishable_key",
            "live_publishable_key",
        ):
            if field_name in payload and isinstance(payload.get(field_name), str):
                current[field_name] = str(payload.get(field_name) or "")
        for field_name in (
            "test_secret_configured",
            "live_secret_configured",
            "webhook_configured",
        ):
            if field_name in payload:
                current[field_name] = bool(payload.get(field_name))
        state["stripe_settings"] = current
        self.save_state(state)
        return current

    def update_plan(
        self,
        *,
        plan_code: str,
        trial_days: int | None = None,
        allowed_services: list[str] | None = None,
        monthly_price: int | None = None,
        yearly_price: int | None = None,
        annual_discount_percent: int | None = None,
    ) -> dict[str, Any]:
        state = self.load_state()
        code = (plan_code or "").strip().lower()
        current = dict(state.get("plan_overrides") or {})
        override = dict(current.get(code) or {})
        if trial_days is not None:
            override["default_trial_days"] = max(1, int(trial_days))
        if allowed_services is not None:
            override["allowed_services"] = [
                normalize_service_name(item) for item in allowed_services if normalize_service_name(item)
            ]
        if monthly_price is not None:
            override["monthly_price"] = max(0, int(monthly_price))
        if yearly_price is not None:
            override["yearly_price"] = max(0, int(yearly_price))
        if annual_discount_percent is not None:
            override["annual_discount_percent"] = max(0, int(annual_discount_percent))
        current[code] = override
        state["plan_overrides"] = current
        updated = self.save_state(state)
        return next(
            plan for plan in updated.get("available_plans") or [] if str(plan.get("code") or "") == code
        )

    def admin_grant_license(
        self,
        *,
        plan_code: str,
        billing_interval: str,
        use_trial: bool,
    ) -> dict[str, Any]:
        state = self.apply_subscription(
            session_id=None,
            plan_code=plan_code,
            billing_interval=billing_interval,
            use_trial=use_trial,
        )
        return self.complete_onboarding(session_id=state.get("activation_session_id"), username="admin")

    def admin_snapshot(self) -> dict[str, Any]:
        state = self.load_state()
        return {
            "license": state,
            "stripe_settings": dict(state.get("stripe_settings") or {}),
            "waiting_list": list(state.get("waiting_list") or []),
            "notification_events": list(state.get("notification_events") or []),
            "eula": {
                "version": str((state.get("eula") or {}).get("current_version") or DEFAULT_EULA_VERSION),
                "records": list((state.get("eula") or {}).get("records") or []),
            },
            "plans": list(state.get("available_plans") or []),
        }
