# Studio Workflow validation repair

`repair_strategy_specs.py` targets **Strategy Studio only**. Run it once for the local Studio and once for the VPS Studio. Neither mode reads or changes trading system packages or deployments. By default it only scans and reports; `--apply` saves a new Studio Workflow version after strict validation.

## Local Studio

Run inside the local Studio service container. The service owns the database connection and the shared SDK is mounted at `/app/packages/ati-shared-sdk`. The `user_admin / tenant_admin` owner scope contains the 39 local Studio Workflows. Scope headers are accepted only with a loopback service URL.

```bash
docker exec cloud-strategy-studio-service python /app/packages/ati-shared-sdk/tools/repair_strategy_specs.py \
  local --base-url http://localhost:8112 \
  --owner-user-id user_admin --tenant-id tenant_admin \
  --report /tmp/studio-repair-local.json
```

Review the report, then choose a main protection rule when that is the validation error:

```bash
docker exec cloud-strategy-studio-service python /app/packages/ati-shared-sdk/tools/repair_strategy_specs.py \
  local --base-url http://localhost:8112 \
  --owner-user-id user_admin --tenant-id tenant_admin \
  --keep-main-protection trailing_stop.atr --apply \
  --report /tmp/studio-repair-local-applied.json
```

The report path is inside the container; copy it with `docker cp cloud-strategy-studio-service:/tmp/studio-repair-local.json ./studio-repair-local.json` or capture stdout. Use `--item-id WORKFLOW_ID` for one Workflow and `--max-items N` for a trial scan.

## VPS Studio

Run the same script against the VPS Studio gateway with an authenticated account Cookie or bearer token. The token controls which owner and tenant Workflows are visible. Repeat with another account only if those Workflows are also in scope. Alternatively, run inside the trusted VPS Studio service container against its loopback URL with the correct `--owner-user-id` and `--tenant-id` values.

```bash
python tools/repair_strategy_specs.py vps \
  --base-url https://YOUR-STUDIO-GATEWAY \
  --cookie-env STUDIO_SESSION_COOKIE \
  --report /tmp/studio-repair-vps.json
```

After reviewing the report, add `--keep-main-protection SEMANTIC --apply` or `--patch-file FILE --apply`. Studio saves a new version; `--activate-studio` additionally activates that version. Without it, the new version is saved but activation is left unchanged.

## Older validation errors

The script does not guess how a trading rule should be changed. It records each original validation path and message. For other errors, provide reviewed JSON Pointer edits keyed by Studio Workflow ID. Paths refer to the Workflow definition returned by the Studio editor endpoint.

```json
{
  "wf-example": [
    {"op": "replace", "path": "/runtimeSpecs/eeSpec/rules/3/enabled", "value": false}
  ]
}
```

Each entry supports `add`, `replace`, and `remove`. The proposed Workflow must pass the Studio validator before save. The script reports failures per Workflow and continues scanning. A nonzero exit code after `--apply` means at least one scanned Workflow was not fully saved.
