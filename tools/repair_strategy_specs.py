#!/usr/bin/env python3
"""Audit and explicitly repair Studio Workflows in one environment per run.

Both ``local`` and ``vps`` target Strategy Studio, never the trading system.
Use an authenticated gateway, or run inside the trusted Studio service
container and supply the owner and tenant scope. The default is read-only.

Examples:
  python tools/repair_strategy_specs.py local --base-url http://localhost:8112 \\
      --owner-user-id user_admin --tenant-id tenant_admin
  python tools/repair_strategy_specs.py vps --base-url https://example.com \\
      --cookie-env STUDIO_SESSION_COOKIE --keep-main-protection trailing_stop.atr \\
      --apply --report /tmp/studio-spec-repair.json

For other old validation errors, pass a JSON file mapping Workflow IDs to
explicit JSON Pointer edits. Paths are relative to the Workflow definition:
  {"wf-43": [{"op": "replace", "path": "/runtimeSpecs/eeSpec/rules/3/enabled", "value": false}]}
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

SDK_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SDK_ROOT / "src"))
sys.path.insert(0, str(Path.cwd()))

import httpx  # noqa: E402
from ati_shared_sdk.common.spec_repair import (  # noqa: E402
    MAIN_PROTECTION_SEMANTICS,
    apply_json_pointer_edits,
    disable_parallel_main_protection,
)


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("environment", choices=("local", "vps"))
    parser.add_argument("--base-url", required=True, help="Studio service or authenticated Studio gateway URL")
    parser.add_argument("--api-prefix", default="/strategy-studio", help="Override the Studio API prefix")
    parser.add_argument("--bearer-token-env", help="Environment variable containing a Studio bearer token")
    parser.add_argument("--cookie-env", help="Environment variable containing a Studio Cookie header value")
    parser.add_argument("--owner-user-id", help="Owner scope for trusted, container-local Studio service access")
    parser.add_argument("--tenant-id", help="Tenant scope for trusted, container-local Studio service access")
    parser.add_argument("--keep-main-protection", choices=sorted(MAIN_PROTECTION_SEMANTICS))
    parser.add_argument("--patch-file", type=Path, help="JSON mapping strategy identifier to explicit edits")
    parser.add_argument("--item-id", help="Only scan one Studio workflow ID")
    parser.add_argument("--max-items", type=int, help="Limit scan size for a trial run")
    parser.add_argument("--apply", action="store_true", help="Save validated new versions; omitted means read-only")
    parser.add_argument("--activate-studio", action="store_true", help="Activate newly saved Studio versions")
    parser.add_argument("--report", type=Path, help="Write a JSON audit report")
    args = parser.parse_args()
    if args.activate_studio and not args.apply:
        parser.error("--activate-studio requires --apply")
    if bool(args.owner_user_id) != bool(args.tenant_id):
        parser.error("--owner-user-id and --tenant-id must be specified together")
    if args.owner_user_id:
        hostname = urlparse(args.base_url).hostname
        if hostname not in {"localhost", "127.0.0.1", "::1"}:
            parser.error("Owner scope headers require a container-local Studio service URL")
    if args.max_items is not None and args.max_items < 1:
        parser.error("--max-items must be positive")
    return args


def _response_issues(status: int, payload: Any) -> list[dict[str, str]]:
    if status == 200 and isinstance(payload, dict):
        return [
            {"path": str(issue.get("path") or ""), "message": str(issue.get("message") or issue)}
            for issue in payload.get("issues", [])
            if isinstance(issue, dict) and issue.get("severity") == "error"
        ]
    detail = payload.get("detail") if isinstance(payload, dict) else payload
    if isinstance(detail, dict):
        rows = detail.get("issues")
        if isinstance(rows, list) and rows:
            return _response_issues(200, {"issues": rows})
        return [{"path": "", "message": str(detail.get("message") or detail.get("code") or detail)[:1000]}]
    if isinstance(detail, list):
        return [
            {"path": ".".join(str(part) for part in row.get("loc", ())), "message": str(row.get("msg") or row)}
            for row in detail if isinstance(row, dict)
        ]
    return [{"path": "", "message": str(detail)[:1000]}]


async def _request(client: httpx.AsyncClient, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
    response = await client.request(method, path, **kwargs)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, {"detail": response.text[:1000]}


def _patch(
    document: dict[str, Any], *, identifier: str,
    keep: str | None, overrides: dict[str, list[dict[str, Any]]],
) -> tuple[dict[str, Any], list[str]]:
    candidate = document
    changes: list[str] = []
    if keep is not None:
        candidate, applied = disable_parallel_main_protection(
            candidate, keep=keep
        )
        changes.extend(applied)
    if identifier in overrides:
        candidate, applied = apply_json_pointer_edits(candidate, overrides[identifier])
        changes.extend(applied)
    return candidate, changes


async def _scan_studio(
    args: argparse.Namespace, client: httpx.AsyncClient,
    overrides: dict[str, list[dict[str, Any]]], prefix: str,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    page = 1
    while True:
        status, listing = await _request(
            client, "GET", f"{prefix}/workflows", params={"page": page, "page_size": 100}
        )
        if status != 200 or not isinstance(listing, dict):
            raise RuntimeError(f"Studio workflow listing failed (HTTP {status}): {_response_issues(status, listing)}")
        items = listing.get("items") or []
        for item in items:
            identifier = str(item.get("workflowId") or "")
            if not identifier or (args.item_id and args.item_id != identifier):
                continue
            if args.max_items and len(results) >= args.max_items:
                return results
            result: dict[str, Any] = {"id": identifier, "name": item.get("name")}
            results.append(result)
            path = f"{prefix}/workflows/{quote(identifier, safe='')}"
            try:
                editor_status, editor = await _request(client, "GET", f"{path}/editor")
                workflow = editor.get("workflow") if isinstance(editor, dict) else None
                if editor_status != 200 or not isinstance(workflow, dict):
                    result["status"] = "read_failed"
                    result["issues"] = _response_issues(editor_status, editor)
                    continue
                check_status, check = await _request(
                    client, "POST", f"{prefix}/workflows/validate", json={"workflow": workflow}
                )
                original_issues = _response_issues(check_status, check)
                result["issues"] = original_issues
                candidate, changes = _patch(
                    workflow, identifier=identifier,
                    keep=args.keep_main_protection, overrides=overrides,
                )
                result["changes"] = changes
                if check_status == 200 and check.get("ok") and not changes:
                    result["status"] = "valid"
                    continue
                if not changes:
                    result["status"] = "unresolved"
                    continue
                candidate_status, validated = await _request(
                    client, "POST", f"{prefix}/workflows/validate", json={"workflow": candidate}
                )
                if candidate_status != 200 or not isinstance(validated, dict) or not validated.get("ok"):
                    result["status"] = "unresolved"
                    result["remainingIssues"] = _response_issues(candidate_status, validated)
                    continue
                if validated.get("normalizedWorkflow") != candidate:
                    result["status"] = "unresolved"
                    result["remainingIssues"] = [{
                        "path": "", "message": "Candidate is not canonical; review normalizedWorkflow before saving"
                    }]
                    continue
                result["status"] = "repairable"
                if not args.apply:
                    continue
                latest_status, latest_editor = await _request(client, "GET", f"{path}/editor")
                if latest_status != 200 or not isinstance(latest_editor, dict) or (
                    latest_editor.get("versionNumber") != editor.get("versionNumber")
                    or latest_editor.get("workflow") != workflow
                ):
                    result["status"] = "stale_source"
                    result["remainingIssues"] = [{
                        "path": "versionNumber",
                        "message": "Workflow changed during scan; rerun before applying",
                    }]
                    continue
                save_status, saved = await _request(
                    client, "PUT", path,
                    json={"workflow": candidate,
                          "changeNote": "Manual SPEC validation repair: " + ", ".join(changes)},
                )
                if save_status != 200 or not isinstance(saved, dict):
                    result["status"] = "save_failed"
                    result["remainingIssues"] = _response_issues(save_status, saved)
                    continue
                result["newVersion"] = saved.get("versionNumber")
                result["status"] = "saved"
                if args.activate_studio and saved.get("versionNumber"):
                    activate_status, activated = await _request(
                        client, "POST", f"{path}/versions/{saved['versionNumber']}/activate"
                    )
                    if activate_status != 200:
                        result["status"] = "activation_failed"
                        result["remainingIssues"] = _response_issues(activate_status, activated)
            except Exception as exc:
                result["status"] = "error"
                result["remainingIssues"] = [{"path": "", "message": str(exc)}]
        total = listing.get("total")
        page_size = listing.get("pageSize") or 100
        if not items or (isinstance(total, int) and page * int(page_size) >= total) or (args.item_id and results):
            break
        page += 1
    return results


async def run(args: argparse.Namespace) -> dict[str, Any]:
    overrides: dict[str, list[dict[str, Any]]] = {}
    if args.patch_file:
        loaded = json.loads(args.patch_file.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict) or not all(isinstance(value, list) for value in loaded.values()):
            raise ValueError("Patch file must map strategy IDs to arrays of JSON Pointer edits")
        overrides = loaded
    headers: dict[str, str] = {}
    if args.bearer_token_env:
        token = os.environ.get(args.bearer_token_env)
        if not token:
            raise ValueError(f"Missing bearer token environment variable: {args.bearer_token_env}")
        headers["Authorization"] = f"Bearer {token}"
    if args.cookie_env:
        cookie = os.environ.get(args.cookie_env)
        if not cookie:
            raise ValueError(f"Missing cookie environment variable: {args.cookie_env}")
        headers["Cookie"] = cookie
    if args.owner_user_id:
        headers.update({
            "x-cloud-user-id": args.owner_user_id,
            "x-cloud-tenant-id": args.tenant_id,
            "x-cloud-session-id": "studio-spec-repair-local",
        })
    prefix = args.api_prefix
    async with httpx.AsyncClient(
        base_url=args.base_url.rstrip("/"), headers=headers, timeout=90.0
    ) as client:
        items = await _scan_studio(args, client, overrides, prefix)
    report = {
        "environment": args.environment,
        "applied": args.apply,
        "scanned": len(items),
        "items": items,
    }
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    args = arguments()
    try:
        report = asyncio.run(run(args))
    except Exception as exc:
        print(f"SPEC repair scan failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if args.apply and any(
        item["status"] not in {"valid", "saved"} for item in report["items"]
    ) else 0


if __name__ == "__main__":
    raise SystemExit(main())
