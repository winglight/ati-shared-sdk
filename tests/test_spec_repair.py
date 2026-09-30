from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
from ati_shared_sdk.common.spec_repair import (
    apply_json_pointer_edits,
    disable_parallel_main_protection,
)


def test_main_protection_choice_preserves_original() -> None:
    lifecycle = {"rules": [
        {"ruleId": "giveback", "semantic": "profit_giveback.percent", "enabled": True},
        {"ruleId": "trailing", "semantic": "trailing_stop.atr", "enabled": True},
    ]}
    source = {"runtimeSpecs": {"eeSpec": lifecycle}}

    patched, changes = disable_parallel_main_protection(
        source, keep="trailing_stop.atr"
    )

    assert source["runtimeSpecs"]["eeSpec"]["rules"][0]["enabled"] is True
    assert patched["runtimeSpecs"]["eeSpec"]["rules"][0]["enabled"] is False
    assert patched["runtimeSpecs"]["eeSpec"]["rules"][1]["enabled"] is True
    assert changes == ["disabled giveback (profit_giveback.percent)"]


def test_main_protection_choice_does_not_guess_when_keep_is_absent() -> None:
    source = {"runtimeSpecs": {"eeSpec": {"rules": [
        {"semantic": "trailing_stop.atr", "enabled": True},
        {"semantic": "profit_giveback.percent", "enabled": True},
    ]}}}
    patched, changes = disable_parallel_main_protection(
        source, keep="protection.staged"
    )
    assert patched == source
    assert changes == []


def test_explicit_json_pointer_edit_preserves_original() -> None:
    source = {"rules": [{"enabled": True}], "metadata": {}}
    patched, changes = apply_json_pointer_edits(source, [
        {"op": "replace", "path": "/rules/0/enabled", "value": False},
        {"op": "add", "path": "/metadata/note", "value": "reviewed"},
    ])
    assert source["rules"][0]["enabled"] is True
    assert patched == {"rules": [{"enabled": False}], "metadata": {"note": "reviewed"}}
    assert changes == ["replace /rules/0/enabled", "add /metadata/note"]


def test_studio_scan_uses_reported_page_size_and_does_not_write() -> None:
    script = Path(__file__).resolve().parents[1] / "tools" / "repair_strategy_specs.py"
    spec = importlib.util.spec_from_file_location("repair_strategy_specs", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    seen: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/strategy-studio/workflows":
            page = int(request.url.params["page"])
            return httpx.Response(200, json={
                "items": [{"workflowId": f"wf-{page}", "name": f"Strategy {page}"}],
                "total": 2, "page": page, "pageSize": 1,
            })
        if request.url.path.endswith("/editor"):
            return httpx.Response(200, json={"workflow": {"workflowId": request.url.path.split("/")[-2]}, "versionNumber": 1})
        if request.url.path.endswith("/validate"):
            return httpx.Response(200, json={"ok": True, "issues": []})
        raise AssertionError(request.url)

    async def scan() -> list[dict]:
        async with httpx.AsyncClient(base_url="http://studio.test", transport=httpx.MockTransport(respond)) as client:
            return await module._scan_studio(
                SimpleNamespace(item_id=None, max_items=None, keep_main_protection=None, apply=False),
                client, {}, "/strategy-studio",
            )

    rows = asyncio.run(scan())
    assert [row["id"] for row in rows] == ["wf-1", "wf-2"]
    assert all(row["status"] == "valid" for row in rows)
    assert not any(method in {"PUT", "DELETE"} for method, _ in seen)


def test_studio_apply_saves_only_validated_explicit_rule_choice() -> None:
    script = Path(__file__).resolve().parents[1] / "tools" / "repair_strategy_specs.py"
    spec = importlib.util.spec_from_file_location("repair_strategy_specs_apply", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    workflow = {"workflowId": "wf-1", "runtimeSpecs": {"eeSpec": {"rules": [
        {"semantic": "profit_giveback.percent", "enabled": True},
        {"semantic": "trailing_stop.atr", "enabled": True},
    ]}}}
    saved: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/strategy-studio/workflows":
            return httpx.Response(200, json={"items": [{"workflowId": "wf-1", "name": "Test"}], "total": 1, "pageSize": 100})
        if request.url.path.endswith("/editor"):
            return httpx.Response(200, json={"workflow": workflow, "versionNumber": 3})
        if request.url.path.endswith("/validate"):
            candidate = json.loads(request.content)["workflow"]
            if candidate["runtimeSpecs"]["eeSpec"]["rules"][0]["enabled"]:
                return httpx.Response(422, json={"detail": [{"loc": ["runtimeSpecs", "eeSpec"], "msg": "two main protections"}]})
            return httpx.Response(200, json={"ok": True, "issues": [], "normalizedWorkflow": candidate})
        if request.method == "PUT":
            saved.append(json.loads(request.content))
            return httpx.Response(200, json={"versionNumber": 4})
        raise AssertionError(request.url)

    async def scan() -> list[dict]:
        async with httpx.AsyncClient(base_url="http://studio.test", transport=httpx.MockTransport(respond)) as client:
            return await module._scan_studio(
                SimpleNamespace(item_id=None, max_items=None, keep_main_protection="trailing_stop.atr", apply=True, activate_studio=False),
                client, {}, "/strategy-studio",
            )

    rows = asyncio.run(scan())
    assert rows[0]["status"] == "saved"
    assert rows[0]["issues"] == [{"path": "runtimeSpecs.eeSpec", "message": "two main protections"}]
    assert saved[0]["workflow"]["runtimeSpecs"]["eeSpec"]["rules"][0]["enabled"] is False
    assert saved[0]["workflow"]["runtimeSpecs"]["eeSpec"]["rules"][1]["enabled"] is True
