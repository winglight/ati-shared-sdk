"""HTTP error envelope for private options APIs without changing legacy APIs."""

from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse

from .errors import OptionDomainError


async def option_error_response(request: Request, exc: OptionDomainError):
    status = exc.status
    if status == 422 and (exc.code.endswith("_STALE") or exc.code.endswith("_EXPIRED") or exc.code in {
            "EXECUTION_TARGET_CHANGED", "IDEMPOTENCY_CONFLICT", "LIFECYCLE_REVISION_CONFLICT", "LIFECYCLE_CAPABILITY_UNAVAILABLE",
            "ACCOUNT_CHECKPOINT_CHANGED", "VERSION_CONFLICT", "CONTENT_HASH_CONFLICT",
            "CONNECTION_FENCED", "ACCOUNT_PROFILE_UNREADY", "BROKER_ACCOUNT_IDENTITY_MISMATCH", "EXECUTION_SWITCH_GATED"}):
        status = 409
    # A missing feasible price target is a domain/input condition, not an outage.
    if status == 422 and exc.code != "PRICE_REFERENCE_UNAVAILABLE" and (exc.code.endswith("_UNAVAILABLE") or exc.code.endswith("_UNCONFIGURED")):
        status = 503
    correlation_id = getattr(request.state, "request_id", None) or str(uuid4())
    return JSONResponse(exc.response(correlation_id), status_code=status)

