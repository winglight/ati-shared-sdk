"""Request correlation and exception handling shared by HTTP services."""
from __future__ import annotations
import asyncio
import logging
import traceback
import uuid
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp
from ati_shared_sdk.app_logging.context import ContextRequestIdManager
LOGGER = logging.getLogger(__name__)

class RequestIdMiddleware(BaseHTTPMiddleware):
    """Bind a request identifier to the logging context for each request."""

    def __init__(self, app: ASGIApp, header_name: str = "X-Request-ID") -> None:
        super().__init__(app)
        self._header_name = header_name
        self._manager = ContextRequestIdManager()

    @staticmethod
    def _build_stacktrace_response(
        *,
        status_code: int,
        message: str,
        stacktrace_text: str | None = None,
        exc_type: str | None = None,
    ) -> JSONResponse:
        payload: dict[str, object] = {"detail": message}
        if stacktrace_text:
            payload["stacktrace"] = stacktrace_text
        if exc_type:
            payload["exception_type"] = exc_type
        return JSONResponse(status_code=status_code, content=payload)

    async def dispatch(self, request, call_next):  # type: ignore[override]
        header_value = request.headers.get(self._header_name)
        request_id = header_value or uuid.uuid4().hex
        token = self._manager.set_request_id(request_id)
        request.state.request_id = request_id
        response: Response | None = None
        try:
            response = await call_next(request)
        except ClientDisconnect:
            # An explicit ASGI disconnect while reading the body is a client
            # cancellation. Retain the correlated outcome for outer telemetry.
            response = Response(status_code=499)
        except asyncio.CancelledError:
            disconnected = False
            try:
                disconnected = await request.is_disconnected()
            except BaseException:
                disconnected = False
            if disconnected:
                # Preserve cancellation semantics when client already disconnected.
                raise
            LOGGER.warning(
                "Request cancelled before response: method=%s path=%s request_id=%s",
                request.method,
                request.url.path,
                request_id,
            )
            response = Response(status_code=503)
        except KeyboardInterrupt:
            raise
        except SystemExit as exc:
            LOGGER.critical(
                "Request aborted by SystemExit: method=%s path=%s request_id=%s code=%s",
                request.method,
                request.url.path,
                request_id,
                getattr(exc, "code", None),
            )
            response = Response(status_code=503)
        except Exception:
            stacktrace_text = traceback.format_exc().strip()
            message = "Unhandled server exception"
            if stacktrace_text:
                message = f"{message}\n{stacktrace_text}"
            LOGGER.exception(
                "Unhandled request exception: method=%s path=%s request_id=%s",
                request.method,
                request.url.path,
                request_id,
            )
            response = self._build_stacktrace_response(
                status_code=500,
                message=message,
                stacktrace_text=stacktrace_text,
            )
        except BaseException as exc:
            stacktrace_text = traceback.format_exc().strip()
            message = f"Unhandled request base exception: {type(exc).__name__}"
            if stacktrace_text:
                message = f"{message}\n{stacktrace_text}"
            LOGGER.critical(
                "Unhandled request base exception: method=%s path=%s request_id=%s type=%s",
                request.method,
                request.url.path,
                request_id,
                type(exc).__name__,
            )
            response = self._build_stacktrace_response(
                status_code=500,
                message=message,
                stacktrace_text=stacktrace_text,
                exc_type=type(exc).__name__,
            )
        finally:
            self._manager.reset(token)
        if response is None:
            response = Response(status_code=500)
        response.headers.setdefault(self._header_name, request_id)
        return response
