"""Request/response correlation checks shared by Runner and its typed client."""

from dataclasses import fields, is_dataclass
from decimal import Decimal

from algo_trader_broker_sdk.options import (
    BrokerOptionBinding, ContractPage, OptionConnectionContext, OptionContract,
    OptionHistoryPage, OptionMarketSnapshot, OptionScope, QualificationBatch, OrderPreview,
)
from algo_trader_broker_sdk.options_capabilities import OptionCapabilities
from algo_trader_broker_sdk.options_account import OptionAccountPermissions, OptionAccountState
from algo_trader_broker_sdk.options_calendar import OptionCalendar
from algo_trader_broker_sdk import dataclass_to_payload
from ..options.account_evidence import account_key
from ..options.canonical import digest
from ..options.errors import OptionDomainError
from ..options.models import ExecutionTarget


def scope_of(request):
    return OptionScope(**{field.name: getattr(request, field.name) for field in fields(OptionScope)})


def nested(value, cls):
    if isinstance(value, cls):
        yield value
    elif is_dataclass(value):
        for field in fields(value):
            yield from nested(getattr(value, field.name), cls)
    elif isinstance(value, tuple):
        for child in value:
            yield from nested(child, cls)


def _valid(condition, message):
    if not condition:
        raise OptionDomainError("BROKER_OPTIONS_RESPONSE_INVALID", message, status=502)


def validate_read_response(request, result, *, adapter_id=None):
    if isinstance(result, OptionConnectionContext):
        _valid((result.broker, result.scope.environment, result.scope.profile_id, result.profile_account_id, result.profile_revision) ==
               (request.broker, request.environment, request.profile_id, request.profile_account_id, request.profile_revision),
               "Context response differs from explicit profile selection.")
        target = ExecutionTarget(account_id=result.scope.account, broker=result.broker, environment=result.scope.environment.upper(),
                                 profile_id=result.scope.profile_id, expected_generation=result.scope.expected_generation)
        _valid(result.scope.execution_target == account_key(target), "Context account identity hash differs.")
        return
    scope = scope_of(request)
    if isinstance(result, OrderPreview):
        _valid(result.currency == "USD", "Option preview must preserve the USD settlement currency.")
    if isinstance(result, OptionCalendar):
        _valid(result.scope == scope and result.trade_date == request.trade_date
               and {row.canonical_id for row in result.sessions} == {binding.canonical_id for binding in request.bindings},
               "Calendar changed scope, date or exact contract set.")
    if isinstance(result, (OptionAccountPermissions, OptionAccountState)):
        _valid(result.scope == scope, "Account response changed execution context.")
    for binding in nested(result, BrokerOptionBinding):
        _valid(binding.account_scope == scope.account and binding.environment == scope.environment and
               (adapter_id is None or binding.adapter_id == adapter_id), "Broker response binding changed execution target.")
    for contract in nested(result, OptionContract):
        _valid(contract.canonical_id == "opt_" + digest(dataclass_to_payload(contract.key)), "Contract economic identity hash differs.")
    if isinstance(result, OptionCapabilities):
        _valid(result.scope == scope and (adapter_id is None or result.adapter_id == adapter_id), "Capability response changed scope.")
    if isinstance(result, QualificationBatch):
        expected = {c.canonical_id: c.key for c in request.contracts}
        _valid({item.canonical_id for item in result.results} == set(expected), "Qualification must resolve every requested contract explicitly.")
        for item in result.results:
            _valid(item.contract is None or item.contract.key == expected[item.canonical_id], "Qualification changed economic contract.")
    if isinstance(result, ContractPage):
        _valid(len(result.contracts) <= request.limit, "Contract page exceeds requested limit.")
        for contract in result.contracts:
            key = contract.key
            _valid(key.underlying == request.underlying and request.expiry_from <= key.expiry <= request.expiry_to and
                   (request.right is None or key.right == request.right) and
                   (request.strike_min is None or Decimal(key.strike) >= Decimal(request.strike_min)) and
                   (request.strike_max is None or Decimal(key.strike) <= Decimal(request.strike_max)),
                   "Contract page includes unrequested contracts.")
    if isinstance(result, OptionMarketSnapshot):
        expected = {binding.canonical_id for binding in request.bindings}
        quoted = {quote.canonical_id for quote in result.quotes}
        missing = set(result.missing_contract_ids)
        _valid(not quoted & missing and quoted | missing == expected and len(missing) == len(result.missing_contract_ids),
               "Every requested contract must be quoted or explicitly missing exactly once.")
        _valid(all(quote.feed == request.feed for quote in result.quotes), "Snapshot changed requested feed.")
    if isinstance(result, OptionHistoryPage):
        from ..options.canonical import utc_datetime
        expected = {binding.canonical_id for binding in request.bindings}
        rows = result.bars + result.quotes + result.trades
        _valid(result.data_kind == request.data_kind and len(rows) <= request.limit, "History changed data kind or exceeds requested limit.")
        for row in rows:
            time = utc_datetime(row.quote_at if result.data_kind == "QUOTE" else row.time)
            _valid(row.canonical_id in expected and utc_datetime(request.time_from) <= time < utc_datetime(request.time_to),
                   "History includes unrequested contract or timestamp.")
        _valid(all(quote.feed == request.feed for quote in result.quotes), "History changed requested feed.")
