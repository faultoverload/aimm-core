"""The API's errors: one shape for every failure.

A1 section 4.4 fixes the shape: ``{"error":{"code":"...","message":"...","detail":null}}``.
The codes are the ones the frontend switches on: ``not_found``, ``invalid_request``,
``unauthorized``, ``forbidden``, ``conflict``, ``source_disabled``, ``login_required``,
``rate_limited``, ``upstream_unavailable`` and ``internal``.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from .http import Response, json_response

__all__ = ["ERROR_CODES", "ApiError", "error_body"]

# the code of every error the API can answer with, and the HTTP status it goes with
ERROR_CODES: Dict[str, int] = {
    "not_found": 404,
    "invalid_request": 400,
    "unauthorized": 401,
    "forbidden": 403,
    "conflict": 409,
    "source_disabled": 409,
    "login_required": 409,
    "rate_limited": 429,
    "upstream_unavailable": 503,
    "internal": 500,
}


class ApiError(Exception):
    """An error the API answers with, instead of a stack trace.

    The message is written for the person reading it: it says what went wrong, not what
    the code did. It never carries a secret.
    """

    def __init__(
        self,
        code: str,
        message: str,
        detail: Optional[Any] = None,
        *,
        status: Optional[int] = None,
    ) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"Unknown error code {code}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail
        self.status = status if status is not None else ERROR_CODES[code]

    def body(self) -> Dict[str, Any]:
        """The JSON body of this error."""
        return {"error": {"code": self.code, "message": self.message, "detail": self.detail}}

    def response(self) -> Response:
        """This error, as the response the API answers with."""
        return json_response(self.body(), status=self.status)


def error_body(code: str, message: str, detail: Optional[Any] = None) -> Dict[str, Any]:
    """The JSON body of an error, without raising it."""
    return {"error": {"code": code, "message": message, "detail": detail}}
