"""Pure qualification and request construction for frozen model references."""
from .canonical import decimal_string, decimal_value as D, digest, utc_datetime
from .errors import require
from .valuation import MODEL_VERSION, OptionValuationRequest
KINDS = ("RATES", "DIVIDENDS", "TRADING_CALENDAR")


def qualify(snapshot_hash, source, manifest, underlying, records, spot_rows, *, research_observation=False):
    origin = utc_datetime(manifest["as_of"])
    documents, receipts = {}, {}
    for kind in KINDS:
        rows = records.get(kind, [])
        require(len(rows) == 1, "MODEL_INPUT_MISSING", "A frozen rate, dividend and calendar reference is required")
        row, pin = rows[0], source["reference_inputs"].get(kind)
        document = row["reference"]
        require(pin is not None and row["source_input_id"] == pin["input_id"] and digest(document) == pin["content_hash"],
            "MODEL_INPUT_CHANGED", "Model reference differs from the snapshot source pin")
        require(row["available_at"] is not None and utc_datetime(row["available_at"]) <= origin and
            utc_datetime(document["checked_at"]) <= origin, "MODEL_INPUT_NOT_POINT_IN_TIME", "Model reference was not known at the snapshot")
        require(document["coverage_complete"] and utc_datetime(document["valid_from"]) <= origin <= utc_datetime(document["valid_to"]),
            "MODEL_INPUT_COVERAGE_UNKNOWN", "Model reference coverage is incomplete")
        documents[kind] = document
        receipts[kind] = dict(input_id=pin["input_id"], content_hash=pin["content_hash"], available_at=row["available_at"])
    require(len(spot_rows) == 1, "UNDERLYING_QUOTE_MISSING", "A single frozen underlying quote is required")
    spot = spot_rows[0]
    require(spot["source"].upper() == manifest["provider"].upper() and spot["feed"] in source["underlying_feeds"] and spot["underlying"] == underlying,
        "MODEL_INPUT_SOURCE_MISMATCH", "Underlying quote must use the snapshot's entitled source")
    require(spot["available_at"] is not None and utc_datetime(spot["available_at"]) <= origin and
        utc_datetime(spot["quote_at"]) <= origin and (research_observation or
            (origin - utc_datetime(spot["quote_at"])).total_seconds() * 1000 <= 30000),
        "UNDERLYING_QUOTE_STALE", "Underlying quote must be known and fresh at the snapshot")
    require(D(spot["bid"]) > 0 and D(spot["ask"]) >= D(spot["bid"]) and D(str(spot["bid_size"])) > 0 and D(str(spot["ask_size"])) > 0,
        "UNDERLYING_QUOTE_INVALID", "Underlying bid/ask must be positive, coherent and sized")
    pin = dict(model_version=MODEL_VERSION, snapshot_hash=snapshot_hash, reference_inputs=receipts,
        underlying_quote_hash=digest(spot), underlying_quote_at=spot["quote_at"], underlying_available_at=spot["available_at"],
        underlying_feed=spot["feed"])
    if research_observation:
        pin['quote_basis'] = 'LAST_KNOWN_RESEARCH_OBSERVATION'
    return dict(pin=pin, documents=documents, spot=spot)


def request_for(context, contract, as_of, policy, budget, quantity, *, research_observation=False):
    docs, spot = context["documents"], context["spot"]
    rates, dividends, calendar = (docs[kind] for kind in KINDS)
    origin = utc_datetime(as_of)
    require(utc_datetime(spot['quote_at']) <= origin and (research_observation or
        abs((utc_datetime(spot["quote_at"]) - origin).total_seconds()) * 1000 <= min(30000, policy["max_age_ms"])),
        "UNDERLYING_QUOTE_STALE", "Underlying quote exceeds the strategy age limit")
    sessions = [item for item in calendar["sessions"] if item["trade_date"] == contract.expiry]
    require(len(sessions) == 1 and not sessions[0]["closed"] and sessions[0]["option_last_trade_at"] is not None,
        "MODEL_CALENDAR_MISSING", "Frozen calendar must include the contract expiry session")
    last_trade = sessions[0]["option_last_trade_at"]
    require(utc_datetime(calendar['valid_from']) <= utc_datetime(last_trade) <= utc_datetime(calendar['valid_to']),
        "MODEL_CALENDAR_MISSING", "Expiry session is outside calendar coverage")
    require(origin < utc_datetime(last_trade), 'CONTRACT_EXPIRED',
        'The contract expiry session has ended; select a later expiry for current valuation.')
    require(rates["compounding"] == "CONTINUOUS" and rates["day_count"] == "ACT_365F" and
        utc_datetime(rates["rate_as_of"]) <= origin, "RATE_INPUT_UNQUALIFIED", "Qualified continuous ACT/365 rates are required")
    require(bool(rates["rate_points"]) and rates["rate_points"][-1]["tenor_seconds"] >= (utc_datetime(last_trade)-origin).total_seconds(),
        "RATE_COVERAGE_UNKNOWN", "Rate curve must cover the contract maturity")
    require(utc_datetime(dividends["valid_to"]) >= utc_datetime(last_trade), "DIVIDEND_COVERAGE_UNKNOWN", "Dividend coverage must extend through expiry")
    return OptionValuationRequest.model_validate(dict(contract=contract.model_dump(mode="json"),
        underlying_price=decimal_string((D(spot["bid"]) + D(spot["ask"])) / 2), valuation_at=as_of, target_at=as_of,
        last_trade_at=last_trade, sigma=None, iv_source=None, iv_as_of=None,
        rate_curve=rates["rate_points"], curve_as_of=rates["rate_as_of"], curve_version=rates["source_revision"],
        dividends=dividends["dividends"], dividend_coverage_complete=dividends["coverage_complete"],
        dividend_coverage_from=dividends["valid_from"], dividend_coverage_to=dividends["valid_to"],
        dividend_version=dividends["source_revision"], calendar_version=calendar["source_revision"],
        tolerance=dict(net_tick="0.01", risk_budget_cash=budget, contract_quantity=quantity)))

