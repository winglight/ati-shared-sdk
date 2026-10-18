"""Shared helpers for Docker-backed runtime control actions."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote

import httpx

UTC = timezone.utc

__all__ = [
    "DockerRuntimeController",
    "ManagedRuntimeTarget",
    "invoke_runtime_action",
    "normalize_docker_host",
    "restart_managed_containers",
    "run_compose_restart",
]


def normalize_docker_host(value: str | None) -> str:
    if value and value.strip():
        return value.strip()
    if Path("/var/run/docker.sock").exists():
        return "unix:///var/run/docker.sock"
    return "http://localhost:2375"


def _parse_started_at(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None


@dataclass(slots=True, frozen=True)
class ManagedRuntimeTarget:
    name: str
    container_id: str
    docker_host: str | None = None


@dataclass(slots=True)
class DockerRuntimeController:
    host: str
    timeout: float = 5.0

    def __post_init__(self) -> None:
        self.host = normalize_docker_host(self.host)
        self.timeout = max(0.2, float(self.timeout))

    async def request(self, method: str, *, path: str) -> httpx.Response:
        host = self.host
        timeout = self.timeout
        if host.startswith("unix://"):
            socket_path = host.replace("unix://", "", 1)
            transport = httpx.AsyncHTTPTransport(uds=socket_path)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://docker", timeout=timeout
            ) as client:
                return await client.request(method, path)

        normalized = host
        if "//" not in normalized:
            normalized = f"http://{normalized}"
        url = f"{normalized.rstrip('/')}{path}"
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.request(method, url)

    async def stream_events(self, *, on_connected=None):
        """Native Docker lifecycle events; an idle stream has no read timeout."""
        host = self.host
        transport = None
        if host.startswith("unix://"):
            transport = httpx.AsyncHTTPTransport(uds=host.replace("unix://", "", 1))
            host = "http://docker"
        elif host.startswith("tcp://"):
            host = "http://" + host[6:]
        elif "://" not in host:
            host = "http://" + host
        async with httpx.AsyncClient(base_url=host, transport=transport,
                timeout=httpx.Timeout(self.timeout, read=None)) as client:
            async with client.stream("GET", "/events", params={"filters": json.dumps({"type": ["container"]})}) as response:
                response.raise_for_status()
                if on_connected is not None:
                    on_connected()
                async for line in response.aiter_lines():
                    if line.strip():
                        payload = json.loads(line)
                        if not isinstance(payload, dict):
                            raise ValueError("Docker event must be an object")
                        yield payload

    async def inspect_container(self, container_id: str) -> dict[str, Any]:
        response = await self.request(
            "GET",
            path=f"/containers/{quote(container_id, safe='')}/json",
        )
        if response.status_code == 404:
            return {"exists": False, "container": container_id}
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            payload = {}
        payload["exists"] = True
        payload["container"] = container_id
        return payload

    async def fetch_container_status(self, container_id: str) -> dict[str, object]:
        payload = await self.inspect_container(container_id)
        if not payload.get("exists"):
            return {
                "container": container_id,
                "running": False,
                "exists": False,
                "status": "not_found",
            }
        state = payload.get("State") if isinstance(payload, dict) else None
        running = None
        state_status = None
        started_at = None
        if isinstance(state, dict):
            running = state.get("Running")
            state_status = state.get("Status")
            started_at = _parse_started_at(state.get("StartedAt"))
        return {
            "container": container_id,
            "running": bool(running) if running is not None else None,
            "exists": True,
            "status": state_status if isinstance(state_status, str) else None,
            "started_at": started_at.isoformat() if started_at else None,
        }

    async def fetch_container_started_at(self, container_id: str) -> datetime | None:
        payload = await self.inspect_container(container_id)
        if not payload.get("exists"):
            return None
        state = payload.get("State") if isinstance(payload, dict) else None
        if not isinstance(state, Mapping):
            return None
        return _parse_started_at(state.get("StartedAt"))

    async def container_action(self, container_id: str, action: str) -> dict[str, object]:
        response = await self.request(
            "POST",
            path=f"/containers/{quote(container_id, safe='')}/{action}",
        )
        succeeded = response.status_code in {200, 204, 304}
        detail = response.text.strip() if response.text else ""
        if not detail:
            detail = "执行成功" if succeeded else f"执行失败（状态 {response.status_code}）"
        return {
            "container": container_id,
            "action": action,
            "succeeded": succeeded,
            "status_code": response.status_code,
            "detail": detail,
        }


async def run_compose_restart(
    *,
    project_root: Path,
    compose_file: str = "docker/docker-compose.yml",
    timeout: float = 60.0,
) -> dict[str, object]:
    command = ("docker", "compose", "-f", compose_file, "restart")
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(project_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return {
            "container": "runtime",
            "action": "restart",
            "succeeded": False,
            "status_code": 127,
            "detail": "未找到 docker 命令",
        }

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        return {
            "container": "runtime",
            "action": "restart",
            "succeeded": False,
            "status_code": 408,
            "detail": f"执行超时（{timeout:.0f}s）",
        }

    stdout_text = stdout.decode("utf-8", errors="ignore").strip()
    stderr_text = stderr.decode("utf-8", errors="ignore").strip()
    succeeded = process.returncode == 0
    detail = stdout_text or stderr_text
    if not detail:
        detail = (
            "执行成功"
            if succeeded
            else f"执行失败（退出码 {process.returncode if process.returncode is not None else -1}）"
        )
    return {
        "container": "runtime",
        "action": "restart",
        "succeeded": succeeded,
        "status_code": process.returncode if process.returncode is not None else -1,
        "detail": detail,
    }


async def restart_managed_containers(
    targets: Sequence[ManagedRuntimeTarget],
    *,
    timeout: float,
    skip_names: set[str] | None = None,
) -> dict[str, object]:
    steps: list[dict[str, object]] = []
    skip_names = skip_names or set()

    for target in targets:
        if target.name in skip_names:
            continue
        controller = DockerRuntimeController(
            host=target.docker_host or "",
            timeout=timeout,
        )
        result = await controller.container_action(target.container_id, "restart")
        result["step"] = target.name
        steps.append(result)

    succeeded = all(step.get("succeeded") for step in steps) if steps else False
    failed_steps = [
        str(step.get("step"))
        for step in steps
        if not step.get("succeeded") and step.get("step")
    ]
    detail = (
        "已通过 Docker API 重启系统容器"
        if succeeded
        else f"Docker API 重启失败：{', '.join(failed_steps) if failed_steps else '未知步骤'}"
    )
    return {
        "container": "runtime",
        "action": "restart",
        "succeeded": succeeded,
        "status_code": 200 if succeeded else 503,
        "detail": detail,
        "steps": steps,
    }


async def invoke_runtime_action(
    url: str,
    *,
    timeout: float,
    payload: Mapping[str, Any] | None = None,
) -> dict[str, object]:
    async with httpx.AsyncClient(timeout=max(0.2, float(timeout))) as client:
        response = await client.post(url, json=dict(payload) if payload else None)
    detail = response.text.strip() if response.text else ""
    return {
        "url": url,
        "succeeded": response.status_code < 400,
        "status_code": response.status_code,
        "detail": detail or ("执行成功" if response.status_code < 400 else f"执行失败（状态 {response.status_code}）"),
    }
