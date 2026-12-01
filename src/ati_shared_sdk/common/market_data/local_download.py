"""User-invoked historical-only downloader. No credentials accepted via web/CLI args."""
from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
import json
import math
import os
from pathlib import Path
import sys
import time

from .local_files import LocalDataError, local_bar_coverage, symbol_token, timeframe_token, utc, write_native_bars

TIMEFRAMES = {"1m": ("1Min", "1 min"), "5m": ("5Min", "5 mins"),
              "15m": ("15Min", "15 mins"), "1h": ("1Hour", "1 hour"), "1d": ("1Day", "1 day")}
DB_SCHEMAS = {"1m": "ohlcv-1m", "1h": "ohlcv-1h", "1d": "ohlcv-1d"}


def comma_list(value: str) -> list[str]:
    result = list(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))
    if not result or len(result) > 50:
        raise LocalDataError("list_must_contain_1_to_50_items")
    return result


def alpaca_rows(symbol: str, timeframe: str, start: datetime, end: datetime, feed: str, *, client=None):
    import httpx
    key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        raise LocalDataError("configure_APCA_API_KEY_ID_and_APCA_API_SECRET_KEY_locally")
    own = client is None
    client = client or httpx.Client(timeout=60, follow_redirects=False)
    rows, page, seen = [], None, set()
    try:
        while True:
            params = {"symbols": symbol, "timeframe": TIMEFRAMES[timeframe][0],
                      "start": start.isoformat(), "end": end.isoformat(), "feed": feed,
                      "adjustment": "raw", "limit": 10000, "sort": "asc"}
            if page:
                params["page_token"] = page
            response = client.get("https://data.alpaca.markets/v2/stocks/bars", params=params,
                                  headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
            if response.status_code != 200:
                raise LocalDataError(f"alpaca_http_{response.status_code}")
            payload = response.json()
            for row in payload.get("bars", {}).get(symbol, []):
                timestamp = utc(row["t"])
                if start <= timestamp < end:
                    rows.append({"timestamp": timestamp, **{field: row[short] for field, short in
                                 (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"), ("volume", "v"))}})
            page = payload.get("next_page_token")
            if not page:
                return rows
            if page in seen:
                raise LocalDataError("alpaca_repeated_page_token")
            seen.add(page)
            time.sleep(0.3)
    finally:
        if own:
            client.close()


async def ib_rows(symbol: str, timeframe: str, start: datetime, end: datetime, args, *, ib=None):
    from ib_async import IB, Contract
    from ib_async.wrapper import RequestError
    # All contracts must be explicit, including stocks; never guess a futures roll.
    contracts = json.loads(Path(args.ib_contracts).read_text()) if args.ib_contracts else {}
    spec = contracts.get(symbol)
    if not isinstance(spec, dict) or not spec.get("conId") or not spec.get("exchange"):
        raise LocalDataError("IB_requires_explicit_conId_and_exchange_per_symbol")
    if set(spec) - {"conId", "exchange"}:
        raise LocalDataError("IB_contract_file_accepts_only_conId_and_exchange")
    requested_con_id = int(spec["conId"])
    contract = Contract(conId=requested_con_id, exchange=str(spec["exchange"]))
    own = ib is None
    ib = ib or IB()
    try:
        if own:
            # IB.connectAsync fetches positions even in readonly mode. The public
            # transport handshake avoids account synchronization entirely.
            ib.wrapper.clientId = args.ib_client_id
            ib.RaiseRequestErrors = True
            await ib.client.connectAsync(args.ib_host, args.ib_port, clientId=args.ib_client_id, timeout=20)
        qualified = await ib.qualifyContractsAsync(contract)
        if len(qualified) != 1 or qualified[0] is None or qualified[0].conId != requested_con_id:
            raise LocalDataError("IB_contract_not_uniquely_qualified")
        rows, cursor = [], end
        while cursor > start:
            lower = max(start, cursor - timedelta(days=1))
            try:
                # Match the UTC page length even across DST. ib_async's internal
                # timeout returns an empty list, so own the deadline here.
                bars = await asyncio.wait_for(ib.reqHistoricalDataAsync(qualified[0], endDateTime=cursor,
                    durationStr=f"{math.ceil((cursor - lower).total_seconds())} S",
                    barSizeSetting=TIMEFRAMES[timeframe][1], whatToShow="TRADES",
                    useRTH=False, formatDate=2, keepUpToDate=False, timeout=0), timeout=120)
            except TimeoutError as exc:
                raise LocalDataError("IB_historical_request_timeout") from exc
            except RequestError as exc:
                if exc.code != 162 or "hmds query returned no data" not in exc.message.lower():
                    raise LocalDataError(f"IB_historical_request_error_{exc.code}") from exc
                bars = []
            for bar in bars:
                # Daily IB dates have no timezone/settlement convention. Do not invent UTC.
                if not isinstance(bar.date, datetime) or bar.date.tzinfo is None:
                    raise LocalDataError("IB_daily_date_requires_session_mapping_use_intraday")
                timestamp = utc(bar.date)
                if lower <= timestamp < cursor:
                    rows.append({"timestamp": timestamp, "open": bar.open, "high": bar.high,
                                 "low": bar.low, "close": bar.close, "volume": bar.volume})
            cursor = lower
            if cursor > start:
                await asyncio.sleep(args.ib_pause)
        return rows, {"conId": int(spec["conId"]), "exchange": str(spec["exchange"])}
    finally:
        if own:
            ib.disconnect()


def databento_quote(client, symbol: str, timeframe: str, start: datetime, end: datetime, dataset: str):
    query = {"dataset": dataset, "symbols": [symbol], "schema": DB_SCHEMAS[timeframe],
             "start": start.isoformat(), "end": end.isoformat(), "stype_in": "raw_symbol"}
    cost = float(client.metadata.get_cost(**query))
    if not math.isfinite(cost) or cost < 0:
        raise LocalDataError("invalid_databento_quote")
    return cost, query


def databento_rows(client, query):
    frame = client.timeseries.get_range(**query).to_df(price_type="float")
    rows = []
    for timestamp, row in frame.iterrows():
        rows.append({"timestamp": utc(timestamp.to_pydatetime()),
                     **{field: row[field] for field in ("open", "high", "low", "close", "volume")}})
    return rows


def parser(default_provider=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--provider", choices=("ib", "alpaca", "databento"), default=default_provider)
    p.add_argument("--symbols", help="Comma-separated exact provider symbols; explicit futures contracts only")
    p.add_argument("--timeframes", help="Comma-separated timeframe list")
    p.add_argument("--start", help="Inclusive ISO timestamp with timezone")
    p.add_argument("--end", help="Exclusive ISO timestamp with timezone")
    p.add_argument("--output-dir", default="/app/data/market-data")
    p.add_argument("--status", action="store_true", help="Read local observed bounds; no network")
    p.add_argument("--execute", action="store_true", help="User explicitly requests downloads (default: plan only)")
    p.add_argument("--feed", choices=("iex", "sip"), default="iex")
    p.add_argument("--dataset", help="Explicit Databento dataset, e.g. GLBX.MDP3")
    p.add_argument("--max-cost", type=float, help="Maximum accepted quoted Databento USD cost, not a guaranteed invoice cap")
    p.add_argument("--confirm-cost", action="store_true", help="Explicitly confirm quoted purchase within --max-cost")
    p.add_argument("--ib-contracts", help="Local JSON: symbol -> {conId, exchange}; no credentials")
    p.add_argument("--ib-host", default="127.0.0.1")
    p.add_argument("--ib-port", type=int, default=4002)
    p.add_argument("--ib-client-id", type=int, default=83)
    p.add_argument("--ib-pause", type=float, default=11.0)
    return p


def run(args, *, input_fn=input, output=print) -> int:
    if args.status:
        output(json.dumps({"items": local_bar_coverage(Path(args.output_dir))}))
        return 0
    for name, prompt in (("provider", "Provider (ib/alpaca/databento): "), ("symbols", "Symbols, comma-separated: "),
                         ("timeframes", "Timeframes, comma-separated: "), ("start", "Start ISO with timezone: "),
                         ("end", "End ISO with timezone (exclusive): ")):
        if not getattr(args, name):
            if not sys.stdin.isatty():
                raise LocalDataError(f"missing_{name}")
            setattr(args, name, input_fn(prompt).strip())
    if args.provider not in {"ib", "alpaca", "databento"}:
        raise LocalDataError("invalid_provider")
    symbols = [symbol_token(s) for s in comma_list(args.symbols)]
    timeframes = [timeframe_token(t) for t in comma_list(args.timeframes)]
    allowed = set(DB_SCHEMAS) if args.provider == "databento" else set(TIMEFRAMES)
    if args.provider == "ib":
        allowed.discard("1d")  # IB daily bars need an explicit session-date mapping.
    if not set(timeframes) <= allowed:
        raise LocalDataError("supported_timeframes_" + "_".join(sorted(allowed)))
    start, end = utc(args.start), utc(args.end)
    if start >= end or args.ib_pause < 11:
        raise LocalDataError("invalid_range_or_IB_pacing_below_11_seconds")
    output(json.dumps({"provider": args.provider, "symbols": symbols, "timeframes": timeframes,
                       "start": start.isoformat(), "end": end.isoformat(), "action": "download" if args.execute else "plan_only"}))
    if not args.execute:
        return 0
    client, queries = None, {}
    if args.provider == "databento":
        if not args.dataset or args.max_cost is None or not math.isfinite(args.max_cost) or args.max_cost < 0:
            raise LocalDataError("Databento_requires_dataset_and_max_cost")
        import databento as db
        if not os.environ.get("DATABENTO_API_KEY"):
            raise LocalDataError("configure_DATABENTO_API_KEY_locally")
        client = db.Historical()
        total = 0.0
        for symbol in symbols:
            for timeframe in timeframes:
                cost, query = databento_quote(client, symbol, timeframe, start, end, args.dataset)
                total += cost
                queries[(symbol, timeframe)] = query
        output(json.dumps({"quoted_usd": total, "max_quoted_usd": args.max_cost,
                           "notice": "Actual provider billing is based on delivered bytes; this is an estimate."}))
        if total > args.max_cost:
            raise LocalDataError("Databento_quote_exceeds_max_cost")
        if not args.confirm_cost and (not sys.stdin.isatty() or input_fn("Confirm quoted purchase? Type YES: ") != "YES"):
            raise LocalDataError("Databento_purchase_not_confirmed")
    failures = 0
    for symbol in symbols:
        for timeframe in timeframes:
            try:
                source = {"provider": args.provider, "symbol": symbol, "timeframe": timeframe}
                if args.provider == "alpaca":
                    source.update({"feed": args.feed, "adjustment": "raw"})
                    rows = alpaca_rows(symbol, timeframe, start, end, args.feed)
                elif args.provider == "ib":
                    rows, contract = asyncio.run(ib_rows(symbol, timeframe, start, end, args))
                    source.update(contract)
                else:
                    source.update({"dataset": args.dataset, "stype_in": "raw_symbol"})
                    rows = databento_rows(client, queries[(symbol, timeframe)])
                rows = [row for row in rows if start <= utc(row["timestamp"]) < end]
                count = write_native_bars(Path(args.output_dir), symbol, timeframe, rows, source)
                output(json.dumps({"symbol": symbol, "timeframe": timeframe, "status": "written",
                                   "row_count": count, "coverage": "observed_bars_not_completeness"}))
            except Exception as exc:
                # Provider exceptions may echo headers/credentials. Never print raw exception bodies.
                failures += 1
                output(json.dumps({"symbol": symbol, "timeframe": timeframe, "status": "failed",
                                   "error_type": type(exc).__name__, "code": str(exc) if isinstance(exc, LocalDataError) else "provider_or_storage_error", "hint": "Check local provider permissions, contract, range and data directory; earlier shards remain."}))
    return 1 if failures else 0


def main(default_provider=None):
    args = parser(default_provider).parse_args()
    try:
        result = run(args)
    except Exception as exc:
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__, "code": str(exc) if isinstance(exc, LocalDataError) else "provider_or_storage_error",
                          "hint": "Check required arguments, local credentials/provider permissions and supported ranges. No raw provider errors are logged."}), file=sys.stderr)
        result = 1
    raise SystemExit(result)


if __name__ == "__main__":
    main()
