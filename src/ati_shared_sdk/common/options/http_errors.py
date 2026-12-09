"""HTTP error envelope for private options APIs without changing legacy APIs."""

import logging
import re
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse

from .errors import OptionDomainError


LOGGER = logging.getLogger(__name__)
INPUT_UNAVAILABLE = frozenset({
    "PRICE_REFERENCE_UNAVAILABLE",
    "OPTION_CALENDAR_DATE_UNAVAILABLE",
    "OPTION_CALENDAR_TIMEZONE_UNAVAILABLE",
})


async def option_error_response(request: Request, exc: OptionDomainError):
    status = exc.status
    if status == 422 and (exc.code.endswith("_STALE") or exc.code.endswith("_EXPIRED") or exc.code in {
            "EXECUTION_TARGET_CHANGED", "IDEMPOTENCY_CONFLICT", "LIFECYCLE_REVISION_CONFLICT", "LIFECYCLE_CAPABILITY_UNAVAILABLE",
            "ACCOUNT_CHECKPOINT_CHANGED", "VERSION_CONFLICT", "CONTENT_HASH_CONFLICT",
            "CONNECTION_FENCED", "ACCOUNT_PROFILE_UNREADY", "BROKER_ACCOUNT_IDENTITY_MISMATCH", "EXECUTION_SWITCH_GATED"}):
        status = 409
    # A missing feasible price target is a domain/input condition, not an outage.
    if status == 422 and exc.code not in INPUT_UNAVAILABLE and (exc.code.endswith("_UNAVAILABLE") or exc.code.endswith("_UNCONFIGURED")):
        status = 503
    correlation_id = getattr(request.state, "request_id", None) or str(uuid4())
    code = exc.code if re.fullmatch(r"[A-Z][A-Z0-9_]{2,95}", exc.code) else None
    request.state.audit_error_code = code
    if status == 503:
        route = getattr(request.scope.get("route"), "path", None)
        LOGGER.warning("Option dependency unavailable", extra={
            "event": "options.dependency_unavailable", "error_code": code or "OPTIONS_UNAVAILABLE",
            "request_id": correlation_id, "route": route, "status_code": status,
            "cause_type": type(exc.__cause__).__name__ if exc.__cause__ is not None else None,
        })
    return JSONResponse(exc.response(correlation_id), status_code=status)

