"""Historical IBKR reads from the Broker Runner's market-data interface."""

import os
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx


@dataclass(frozen=True)
class IbkrHistoryBar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


class IbkrRunnerError(RuntimeError):
    def __init__(self, status: int, detail: str, provider_code: int | None = None, request_id: int | None = None):
        super().__init__(detail)
        self.status = status
        self.provider_code = provider_code
        self.request_id = request_id


class IbkrResearchClient:
    def __init__(self, client: httpx.AsyncClient, endpoint: str | None = None):
        self.client = client
        self.endpoint = (endpoint or os.environ.get('ATI_IBKR_RESEARCH_RUNNER_URL')
                         or 'http://127.0.0.1:8115').rstrip('/')

    async def _read(self, resource, payload, timeout):
        response = await self.client.post(f'{self.endpoint}/broker/market/ibkr-research/{resource}',
                                          json=payload, timeout=timeout, follow_redirects=False)
        try:
            result = response.json()
        except ValueError:
            result = None
        if not response.is_success:
            error = result.get('detail', result) if isinstance(result, dict) else {}
            details = error.get('details') if isinstance(error, dict) else None
            code = details.get('provider_code') if isinstance(details, dict) else None
            request_id = details.get('request_id') if isinstance(details, dict) else None
            message = (error.get('message') or error.get('code')) if isinstance(error, dict) else None
            raise IbkrRunnerError(response.status_code, str(message or 'Broker Runner historical request failed'),
                                  code, request_id)
        if not isinstance(result, dict) or not isinstance(result.get('items'), list):
            raise IbkrRunnerError(502, 'Broker Runner historical response is invalid')
        return result['items']

    async def contracts(self, contract: dict, *, timeout: float = 30):
        return await self._read('contracts', {'contract': contract}, timeout)

    async def bars(self, contract: dict, *, end: datetime, duration: str, bar_size: str,
                   what_to_show: str = 'TRADES', use_rth: bool = True, timeout: float = 120):
        result = await self._read('bars', {'contract': contract, 'end': end.isoformat(), 'duration': duration,
                                          'bar_size': bar_size, 'what_to_show': what_to_show, 'use_rth': use_rth}, timeout)
        bars = []
        for row in result:
            try:
                moment = datetime.fromisoformat(row['time'])
                if moment.utcoffset() is None:
                    raise ValueError('Missing timezone')
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError('IBKR historical response has an invalid bar timestamp') from exc
            try:
                bars.append(IbkrHistoryBar(moment, row['open'], row['high'], row['low'], row['close'], row['volume']))
            except KeyError as exc:
                raise ValueError('IBKR historical response has missing bar fields') from exc
        return bars


def ibkr_provider_diagnostic(value: Any) -> str:
    """Keep useful provider text, not contract/account/credential payloads."""
    if not isinstance(value, str) or not value.strip():
        return "[provider message not supplied]"
    if len(value) > 4096:
        return "[provider message omitted: exceeds diagnostic limit]"
    # Do not persist ANSI/control sequences or multi-line log injection.
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
    value = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    # API errors may mention accounts or configuration. Redact labeled values
    # (including quoted values), IB account identifiers, emails and URLs.
    value = re.sub(
        r"(?i)\b(account(?:[_ -]?(?:id|number))?|username|user|password|passwd|"
        r"(?:client[_ -]?)?secret|(?:(?:access|refresh|session)[_ -]?)?token|api[-_ ]?key|authorization)"
        r"[\"']?(\s*[:=]\s*|\s+)(?:\"[^\"]*\"|'[^']*'|(?:Bearer|Basic)\s+[^\s,;]+|[^\s,;]+)",
        lambda match: match.group(1) + "=[redacted]", value,
    )
    value = re.sub(r"(?i)\b(?:DU|DF|U|F)\d{5,}\b", "[redacted]", value)
    value = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[redacted]", value)
    value = re.sub(r"(?i)\b(?:https?|wss?)://\S+", "[redacted]", value)
    value = re.sub(r"\b[A-Za-z0-9_+/=-]{24,}\b|\b\d{6,}\b", "[redacted]", value)
    return value[:512] + (" [truncated]" if len(value) > 512 else "")
