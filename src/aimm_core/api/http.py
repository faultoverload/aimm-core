"""The little HTTP layer the API is built on.

The engine's API has to be small, private and dependency-free: it runs inside the engine
container, on the internal Docker network only, and it must not pull a web framework into
``aimm-core``'s dependencies (the library is used by the collectors, the importer and the
command line tools, none of which serve HTTP).

So the API is a WSGI application built on the standard library. ``wsgiref`` serves it, and
a test can call it directly - no socket, no server, no port.

This module holds the pieces the routes need:

* :class:`Request` - what the caller asked for (the path, the query, the JSON body);
* :class:`Response` - what the route answers with;
* :func:`json_response` - a JSON body, with the status code that goes with it.

The JSON is the contract of A1 section 4.4: every error is
``{"error":{"code":"...","message":"...","detail":null}}`` and every list is
``{"<name>":[...],"total":n,"limit":...,"offset":...}``.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs

__all__ = [
    "Request",
    "Response",
    "json_response",
    "parse_json_body",
    "text_response",
]

# the biggest body the API reads, in bytes: a listing action is a few hundred bytes, and a
# body bigger than this is somebody probing the port, not the web app
MAX_BODY = 1 << 20


class Request:
    """What the caller asked for."""

    def __init__(
        self,
        method: str,
        path: str,
        query: str = "",
        headers: Optional[Mapping[str, str]] = None,
        body: bytes = b"",
    ) -> None:
        self.method = method.upper()
        self.path = path
        self.query = query
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body = body

    @property
    def args(self) -> Dict[str, List[str]]:
        """The query parameters, as ``name -> [values]``."""
        return parse_qs(self.query, keep_blank_values=True)

    def arg(self, name: str, default: str = "") -> str:
        """One query parameter, the first one, or the default."""
        values = self.args.get(name)
        if not values:
            return default
        return values[0]

    def arg_int(self, name: str, default: Optional[int] = None) -> Optional[int]:
        """One query parameter as a number, None when it is not one."""
        raw = self.arg(name, "").strip()
        if not raw:
            return default
        try:
            return int(raw)
        except ValueError:
            return default

    def arg_float(self, name: str, default: Optional[float] = None) -> Optional[float]:
        """One query parameter as a number, None when it is not one."""
        raw = self.arg(name, "").strip()
        if not raw:
            return default
        try:
            return float(raw)
        except ValueError:
            return default

    def arg_bool(self, name: str, default: bool = False) -> bool:
        """One query parameter as a yes or no.

        ``1``, ``true``, ``yes`` and ``on`` mean yes; ``0``, ``false``, ``no`` and ``off``
        mean no. Anything else means the default: a parameter nobody understands must not
        change what the caller sees.
        """
        raw = self.arg(name, "").strip().lower()
        if not raw:
            return default
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        return default

    def bearer(self) -> Optional[str]:
        """The bearer token of the ``Authorization`` header, None when there is none."""
        raw = self.headers.get("authorization", "")
        scheme, _, given = raw.partition(" ")
        if scheme.lower() != "bearer":
            return None
        return given.strip() or None

    def json(self) -> Any:
        """The body as JSON, ``{}`` when it is empty and None when it is not JSON.

        A body that is not JSON is not an error here: the route decides what a missing or
        broken body means.
        """
        if not self.body:
            return {}
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None


class Response:
    """What a route answers with.

    A response either carries its body (``body``) or a stream of bytes that come as they
    happen (``stream``) - the event stream is the only one that streams.
    """

    def __init__(
        self,
        status: int = 200,
        body: bytes = b"",
        content_type: str = "application/json",
        headers: Optional[Iterable[Tuple[str, str]]] = None,
        stream: Optional[Callable[[], Iterable[bytes]]] = None,
    ) -> None:
        self.status = status
        self.body = body
        self.content_type = content_type
        self.headers: List[Tuple[str, str]] = list(headers or [])
        self.stream = stream


def json_response(payload: Any, status: int = 200, **headers: str) -> Response:
    """A JSON body, with the status code that goes with it.

    The body is written compactly and with the keys sorted, so that two calls with the
    same data answer with the same bytes: a test can compare them, and a cache works.
    """
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str).encode("utf-8")
    return Response(
        status=status, body=body, content_type="application/json", headers=list(headers.items())
    )


def text_response(
    text: str, status: int = 200, content_type: str = "text/plain; charset=utf-8"
) -> Response:
    """A plain text body."""
    return Response(status=status, body=text.encode("utf-8"), content_type=content_type)


def parse_json_body(request: Request) -> Tuple[Dict[str, Any], Optional[str]]:
    """(the body as an object, the reason it is not one).

    The reason is None when the body is fine. It is a message for the person reading it,
    not a stack trace.
    """
    value = request.json()
    if value is None:
        return {}, "The request body is not JSON."
    if not isinstance(value, dict):
        return {}, "The request body must be a JSON object."
    return value, None


# a WSGI application: (environ, start_response) -> an iterable of bytes
WsgiApp = Callable[[Dict[str, Any], Callable[..., Any]], Iterable[bytes]]
