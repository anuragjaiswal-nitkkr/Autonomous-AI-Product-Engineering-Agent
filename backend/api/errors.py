"""One JSON error shape for every failure:  {"error": {"code": "...", "message": "..."}}

The existing core exceptions are mapped to HTTP status codes here, so routes can simply call the core
functions and let their exceptions bubble up. A stack trace or a secret is never sent to the client:
unexpected errors are logged on the server and the client gets a generic 500.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.agents.review import ReviewError
from backend.core.auth import AuthError, InvalidToken
from backend.core.llm import LLMError
from backend.core.rbac import PermissionDenied
from backend.engine.fsm import IllegalTransition

logger = logging.getLogger("backend.api")


class ApiError(Exception):
    """Raised by routes for an expected failure with a specific HTTP status."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def error_response(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


# core exception -> (HTTP status, error code). The message is the exception's own text, which never
# contains a secret (PermissionDenied names the role and the allowed roles; InvalidToken says why).
CORE_ERRORS: dict[type[Exception], tuple[int, str]] = {
    AuthError: (401, "invalid_login"),
    InvalidToken: (401, "invalid_token"),
    PermissionDenied: (403, "forbidden"),
    # (no LookupError -> 404: KeyError is a LookupError, so a bug would look like "not found".
    #  Routes check that rows exist and raise ApiError(404) themselves.)
    IllegalTransition: (409, "illegal_transition"),
    ReviewError: (409, "conflict"),
    LLMError: (503, "llm_unavailable"),
}


def describe_error(error: Exception) -> tuple[int, str, str] | None:
    """(HTTP status, code, safe message) for an ApiError or a known core exception; None for anything else.
    Used by the HTTP handlers below AND by the Streamlit DirectClient, so both modes report the same."""
    if isinstance(error, ApiError):
        return error.status, error.code, error.message
    for exception_type, (status, code) in CORE_ERRORS.items():
        if isinstance(error, exception_type):
            message = "the AI model is unavailable; try again later" if code == "llm_unavailable" else str(error)
            return status, code, message
    return None


def install_error_handlers(app: FastAPI) -> None:
    def known_error(_request: Request, error: Exception) -> JSONResponse:
        described = describe_error(error)
        assert described is not None      # registered only for ApiError and the CORE_ERRORS types
        return error_response(*described)

    for exception_type in (ApiError, *CORE_ERRORS):
        app.add_exception_handler(exception_type, known_error)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, error: RequestValidationError) -> JSONResponse:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in error.errors())
        return error_response(422, "invalid_request", problems)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, error: StarletteHTTPException) -> JSONResponse:
        return error_response(error.status_code, "http_error", str(error.detail))

    @app.exception_handler(Exception)
    async def unexpected(_request: Request, error: Exception) -> JSONResponse:
        logger.exception("unexpected error: %s", type(error).__name__)   # full details stay in the server log
        return error_response(500, "internal_error", "unexpected server error")
