"""Configuration helpers for the Simulation service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from ati_shared_sdk.common.env_shared import parse_env_file

__all__ = [
    "SimulationServiceSettings",
    "load_sim_service_settings",
    "load_sim_service_example_defaults",
]


_SIM_ENV_PATH = Path(__file__).resolve().parents[2] / "config" / "sim_service.env.example"
_TRUTHY = {"1", "true", "yes", "on"}


@dataclass(slots=True, frozen=True)
class SimulationServiceSettings:
    app_name: str = "Simulation Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str = "/openapi.json"
    request_id_header: str = "X-Request-ID"
    default_timeout_ms: int = 80
    default_mc_paths: int = 5000
    dry_run_default: bool = True
    service_registry_enabled: bool = True
    service_registry_name: str = "simulation"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8111
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in _TRUTHY


def _normalise_env(env: Mapping[str, object] | None) -> dict[str, str]:
    if env is None:
        return dict(os.environ)
    resolved: dict[str, str] = {}
    for key, value in env.items():
        if value is None:
            continue
        resolved[key] = value if isinstance(value, str) else str(value)
    return resolved


def load_sim_service_example_defaults() -> dict[str, str]:
    if _SIM_ENV_PATH.exists():
        return parse_env_file(_SIM_ENV_PATH)
    defaults = SimulationServiceSettings()
    return {
        "SIM_APP_NAME": defaults.app_name,
        "SIM_APP_VERSION": defaults.version,
        "SIM_APP_DEBUG": "false",
        "SIM_DOCS_URL": defaults.docs_url or "",
        "SIM_REDOC_URL": defaults.redoc_url or "",
        "SIM_OPENAPI_URL": defaults.openapi_url,
        "SIM_REQUEST_ID_HEADER": defaults.request_id_header,
        "SIM_DEFAULT_TIMEOUT_MS": str(defaults.default_timeout_ms),
        "SIM_DEFAULT_MC_PATHS": str(defaults.default_mc_paths),
        "SIM_DRY_RUN_DEFAULT": "true" if defaults.dry_run_default else "false",
        "SIM_SERVICE_REGISTRY_ENABLED": "true" if defaults.service_registry_enabled else "false",
        "SIM_SERVICE_REGISTRY_NAME": defaults.service_registry_name,
        "SIM_SERVICE_REGISTRY_SCHEME": defaults.service_registry_scheme,
        "SIM_SERVICE_REGISTRY_HOST": defaults.service_registry_host,
        "SIM_SERVICE_REGISTRY_PORT": str(defaults.service_registry_port),
        "SIM_SERVICE_REGISTRY_URL": defaults.service_registry_url or "",
        "SIM_SERVICE_REGISTRY_KEY": defaults.service_registry_key,
        "SIM_SERVICE_REGISTRY_HEARTBEAT": str(defaults.service_registry_heartbeat),
        "SIM_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": str(
            defaults.service_registry_registration_attempts
        ),
        "SIM_SERVICE_REGISTRY_RESTART_MODE": defaults.service_registry_restart_mode or "",
        "SIM_SERVICE_REGISTRY_DOCKER_CONTAINER": defaults.service_registry_docker_container or "",
        "SIM_SERVICE_REGISTRY_DOCKER_HOST": defaults.service_registry_docker_host or "",
    }


def load_sim_service_settings(env: Mapping[str, object] | None = None) -> SimulationServiceSettings:
    env_map = load_sim_service_example_defaults()
    env_map.update(_normalise_env(env))
    defaults = SimulationServiceSettings()
    return SimulationServiceSettings(
        app_name=env_map.get("SIM_APP_NAME", defaults.app_name),
        version=env_map.get("SIM_APP_VERSION", defaults.version),
        debug=_coerce_bool(env_map.get("SIM_APP_DEBUG"), default=defaults.debug),
        docs_url=env_map.get("SIM_DOCS_URL", defaults.docs_url or "") or None,
        redoc_url=env_map.get("SIM_REDOC_URL", defaults.redoc_url or "") or None,
        openapi_url=env_map.get("SIM_OPENAPI_URL", defaults.openapi_url),
        request_id_header=env_map.get("SIM_REQUEST_ID_HEADER", defaults.request_id_header),
        default_timeout_ms=max(
            1, int(env_map.get("SIM_DEFAULT_TIMEOUT_MS", str(defaults.default_timeout_ms)))
        ),
        default_mc_paths=max(
            1, int(env_map.get("SIM_DEFAULT_MC_PATHS", str(defaults.default_mc_paths)))
        ),
        dry_run_default=_coerce_bool(
            env_map.get("SIM_DRY_RUN_DEFAULT"),
            default=defaults.dry_run_default,
        ),
        service_registry_enabled=_coerce_bool(
            env_map.get("SIM_SERVICE_REGISTRY_ENABLED"),
            default=defaults.service_registry_enabled,
        ),
        service_registry_name=env_map.get(
            "SIM_SERVICE_REGISTRY_NAME", defaults.service_registry_name
        ),
        service_registry_scheme=env_map.get(
            "SIM_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme
        ),
        service_registry_host=env_map.get(
            "SIM_SERVICE_REGISTRY_HOST", defaults.service_registry_host
        ),
        service_registry_port=int(
            env_map.get("SIM_SERVICE_REGISTRY_PORT", str(defaults.service_registry_port))
        ),
        service_registry_url=(
            env_map.get("SIM_SERVICE_REGISTRY_URL", defaults.service_registry_url or "") or None
        ),
        service_registry_key=env_map.get(
            "SIM_SERVICE_REGISTRY_KEY", defaults.service_registry_key
        ),
        service_registry_heartbeat=float(
            env_map.get(
                "SIM_SERVICE_REGISTRY_HEARTBEAT",
                str(defaults.service_registry_heartbeat),
            )
        ),
        service_registry_registration_attempts=max(
            1,
            int(
                env_map.get(
                    "SIM_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS",
                    str(defaults.service_registry_registration_attempts),
                )
            ),
        ),
        service_registry_restart_mode=(
            env_map.get(
                "SIM_SERVICE_REGISTRY_RESTART_MODE",
                defaults.service_registry_restart_mode or "",
            )
            or None
        ),
        service_registry_docker_container=(
            env_map.get(
                "SIM_SERVICE_REGISTRY_DOCKER_CONTAINER",
                defaults.service_registry_docker_container or "",
            )
            or None
        ),
        service_registry_docker_host=(
            env_map.get(
                "SIM_SERVICE_REGISTRY_DOCKER_HOST",
                defaults.service_registry_docker_host or "",
            )
            or None
        ),
    )
