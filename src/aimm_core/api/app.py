"""The engine's API: a WSGI application, and the server that runs it.

The API is private: it listens on a port of the internal Docker network only, and there
is no route to it from the outside. The web app (the viewer) is the only thing that
talks to it, and it proves itself with a bearer token that lives in a file on disk.

What the API is for (A1 section 3f): the web app must not read the engine's SQLite file.
Two writers corrupt a database. So everything the viewer shows comes through these
routes, and the JSON they return stays compatible with what the viewer reads today, so
that the viewer becomes a client swap.

How it is built: the standard library only. ``aimm-core`` is a library that the
collectors, the importer and the command line tools all import; it does not serve HTTP,
and it does not pull a web framework into its dependencies for one feature. The API is a
WSGI application, served by ``wsgiref`` in production and called directly by the tests.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from http.server import HTTPServer
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from wsgiref.simple_server import WSGIRequestHandler, make_server

from ..estate_hunter.migrations import apply_migrations
from ..estate_hunter.repository import Repository
from .auth import DEFAULT_TOKEN_PATH, ServiceToken
from .errors import ApiError
from .events import EventBus
from .http import MAX_BODY, Request, Response, json_response
from .repository import LockedRepository
from .routes import AnyRepository, Routes

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "ApiApp",
    "create_app",
    "serve",
]

logger = logging.getLogger("aimm.api")

# where the API listens by default: every address of the container, so that the other
# containers of the network reach it. The network itself is the boundary; the token is
# the second one.
DEFAULT_HOST = "0.0.0.0"  # noqa: S104 - the API is for the other containers, not for the world
# the port: a private one, not the one the web UI uses
DEFAULT_PORT = 8787

# the base path of the API
BASE = "/api/v1"


class ApiApp:
    """The API, as a WSGI application.

    It holds the repository (over the engine's own connection, so that the engine stays
    the only writer of the file), the service token and the routes.
    """

    def __init__(
        self,
        repository: AnyRepository,
        token: ServiceToken,
        *,
        events: Optional[EventBus] = None,
        now: Optional[Callable[[], float]] = None,
    ) -> None:
        self.repo = repository
        self.token = token
        # the bus is called ``bus`` and not ``events``: ``events`` is the name of the
        # route below, and the route table holds the method
        self.bus = events if events is not None else EventBus()
        self.routes = Routes(
            repository,
            events=self.bus,
            stream=self.stream_events,
            **({"now": now} if now else {}),
        )
        self._table = self._build_table()

    # --- the routing ------------------------------------------------------------------------

    def _build_table(self) -> List[Tuple[str, List[str], Callable[..., Response], bool]]:
        """The routes: (method, the parts of the path, the handler, whether a token is needed).

        The path of a route is a list of parts; a part in braces is a value the handler
        takes. The routes are matched in order, and the first one that fits wins.
        """
        return [
            ("GET", ["health"], self.routes.health, False),
            ("GET", ["version"], self.routes.version, True),
            ("GET", ["hunts"], self.routes.hunts, True),
            ("POST", ["hunts"], self.routes.create_hunt, True),
            ("GET", ["hunts", "{hunt_id}"], self.routes.hunt, True),
            ("GET", ["listings"], self.routes.listings, True),
            ("GET", ["listings", "{source_listing_id}"], self.routes.listing, True),
            (
                "POST",
                ["listings", "{source_listing_id}", "thumbs"],
                self.routes.thumbs,
                True,
            ),
            ("POST", ["listings", "{source_listing_id}", "dismiss"], self.routes.dismiss, True),
            ("POST", ["listings", "{source_listing_id}", "note"], self.routes.note, True),
            ("POST", ["listings", "{source_listing_id}", "watch"], self.routes.watch, True),
            ("DELETE", ["listings", "{source_listing_id}", "watch"], self.routes.unwatch, True),
            ("GET", ["watchlist"], self.routes.watchlist, True),
            ("GET", ["rules"], self.routes.rules, True),
            ("POST", ["rules"], self.routes.create_rule, True),
            ("GET", ["rules", "pending"], self.routes.pending_rules, True),
            (
                "POST",
                ["rules", "pending", "{change_id}", "approve"],
                self.routes.approve_rule,
                True,
            ),
            ("POST", ["rules", "pending", "{change_id}", "reject"], self.routes.reject_rule, True),
            ("GET", ["rules", "{version}"], self.routes.rule_version, True),
            ("GET", ["sources"], self.routes.sources, True),
            ("GET", ["health", "sources"], self.routes.source_health, True),
            ("GET", ["runs"], self.routes.runs, True),
            ("GET", ["runs", "{run_id}"], self.routes.run, True),
            ("GET", ["stats", "tokens"], self.routes.stats_tokens, True),
            ("GET", ["stats", "listings"], self.routes.stats_listings, True),
            ("GET", ["events"], self.routes.events, True),
        ]

    def _match(
        self, method: str, path: str
    ) -> Tuple[Optional[Callable[..., Response]], Dict[str, str], bool]:
        """(the handler, the values of the path, whether a token is needed).

        The handler is None when no route fits. A path that fits a route but not its
        method is a 405, not a 404: the route exists, the verb does not.
        """
        parts = [part for part in path.split("/") if part]
        allowed: List[str] = []
        for route_method, route_parts, handler, needs_token in self._table:
            if len(route_parts) != len(parts):
                continue
            values: Dict[str, str] = {}
            for route_part, part in zip(route_parts, parts, strict=True):
                if route_part.startswith("{") and route_part.endswith("}"):
                    values[route_part[1:-1]] = part
                elif route_part != part:
                    break
            else:
                if route_method == method:
                    return handler, values, needs_token
                allowed.append(route_method)
        if allowed:
            raise ApiError(
                "invalid_request",
                f"The path {path} does not take {method}.",
                {"allowed": sorted(set(allowed))},
                status=405,
            )
        return None, {}, False

    # --- the WSGI call ---------------------------------------------------------------------

    def __call__(
        self, environ: Dict[str, Any], start_response: Callable[..., Any]
    ) -> Iterable[bytes]:
        """Serve one request."""
        request = _request_of(environ)
        try:
            response = self.handle(request)
        except ApiError as e:
            response = e.response()
        except Exception as e:
            logger.exception("The API route %s failed", request.path)
            response = json_response(
                {
                    "error": {
                        "code": "internal",
                        "message": "The request could not be answered.",
                        "detail": type(e).__name__,
                    }
                },
                status=500,
            )
        if response.stream is not None:
            # the event stream: the bytes come as they happen, and the length is unknown
            start_response(
                "200 OK",
                [
                    ("content-type", response.content_type),
                    ("cache-control", "no-cache"),
                    ("x-accel-buffering", "no"),
                ],
            )
            return response.stream()
        return _send(response, start_response)

    def handle(self, request: Request) -> Response:
        """Answer one request."""
        path = request.path
        if path != BASE and not path.startswith(BASE + "/"):
            raise ApiError("not_found", f"There is no endpoint {path}.")
        rest = path[len(BASE) :]
        handler, values, needs_token = self._match(request.method, rest)
        if handler is None:
            raise ApiError("not_found", f"There is no endpoint {path}.")
        if needs_token:
            # the token is checked in constant time, so that the time the answer takes
            # does not say how much of the token was right
            self.token.check(request.bearer())
        return handler(request, **values)

    def stream_events(self) -> Iterable[bytes]:
        """The event stream, in the text/event-stream format.

        The stream never ends by itself: the client closes it. A comment line goes first,
        so that the client knows the stream is open (and a proxy that waits for the first
        byte lets it through).
        """
        yield b": the stream is open\n\n"
        for event in self.bus.subscribe(timeout=1.0):
            yield event.sse().encode("utf-8")


def _request_of(environ: Dict[str, Any]) -> Request:
    """The WSGI environment, as a request."""
    headers: Dict[str, str] = {}
    for key, value in environ.items():
        if key.startswith("HTTP_"):
            headers[key[5:].replace("_", "-").lower()] = value
    if environ.get("CONTENT_TYPE"):
        headers["content-type"] = environ["CONTENT_TYPE"]
    if environ.get("CONTENT_LENGTH"):
        headers["content-length"] = environ["CONTENT_LENGTH"]
    try:
        length = min(int(environ.get("CONTENT_LENGTH") or 0), MAX_BODY)
    except (TypeError, ValueError):
        length = 0
    body = environ["wsgi.input"].read(length) if length > 0 else b""
    return Request(
        method=environ.get("REQUEST_METHOD", "GET"),
        path=environ.get("PATH_INFO", "/"),
        query=environ.get("QUERY_STRING", ""),
        headers=headers,
        body=body,
    )


def _send(response: Response, start_response: Callable[..., Any]) -> Iterable[bytes]:
    """Send a response the WSGI way."""
    headers: List[Tuple[str, str]] = [
        ("content-type", response.content_type),
        ("content-length", str(len(response.body))),
    ]
    headers.extend(response.headers)
    start_response(f"{response.status} {_reason(response.status)}", headers)
    return [response.body]


def _reason(status: int) -> str:
    """The reason of a status code, as the HTTP spellings say it."""
    return {
        200: "OK",
        201: "Created",
        204: "No Content",
        400: "Bad Request",
        401: "Unauthorized",
        403: "Forbidden",
        404: "Not Found",
        405: "Method Not Allowed",
        409: "Conflict",
        429: "Too Many Requests",
        500: "Internal Server Error",
        503: "Service Unavailable",
    }.get(status, "Unknown")


def create_app(
    db_path: str,
    *,
    token_path: Optional[str] = DEFAULT_TOKEN_PATH,
    # the name of the environment variable the token may come from; not a secret itself
    token_env: str = "AIMM_ENGINE_TOKEN",  # noqa: S107 - this is the name of a variable
    connection: Optional[sqlite3.Connection] = None,
    events: Optional[EventBus] = None,
    now: Optional[Callable[[], float]] = None,
) -> ApiApp:
    """The API, over the database at ``db_path``.

    ``connection`` is the engine's own connection, when the API runs inside the engine:
    then the engine stays the only writer of the file, and the API writes through it.
    Without it the API opens the file itself, with the WAL mode the engine uses, so
    that the readers do not block the writer.
    """
    if connection is None:
        connection = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            # a database on a file system that has no WAL still works, just with less
            # concurrency: the readers wait for the writer instead of running beside it
            pass
        connection.execute("PRAGMA foreign_keys=ON")
    else:
        connection.row_factory = sqlite3.Row
    apply_migrations(connection)
    token = ServiceToken.load(token_path, env_var=token_env)
    if not token.configured:
        logger.warning(
            "The engine's service token is not configured: every request but the health "
            "check is refused. The token is read from %s (mode 0600), or from %s.",
            token_path,
            token_env,
        )
    return ApiApp(LockedRepository(Repository(connection)), token, events=events, now=now)


class _QuietHandler(WSGIRequestHandler):
    """The request handler, without the access log on stderr.

    The engine logs its own lines, as JSON (A1 section 6.7); a second, unstructured log
    line per request would only make the real ones harder to find.
    """

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class
        logger.debug("%s - %s", self.address_string(), format % args)


def serve(
    app: ApiApp,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    on_ready: Optional[Callable[[int], None]] = None,
) -> "HTTPServer":
    """Serve the API until the process is stopped.

    The server runs in its own thread, so that the engine's event loop keeps running
    beside it. ``on_ready`` is called with the port when the server listens, so that the
    caller may say so in its log.

    The server is returned, so that the caller may stop it (``server.shutdown()``).
    """
    server = make_server(host, port, app, handler_class=_QuietHandler)
    bound = server.server_port
    if on_ready is not None:
        on_ready(bound)
    logger.info("The engine's API listens on %s:%s", host, bound)
    thread = threading.Thread(target=server.serve_forever, name="aimm-api", daemon=True)
    thread.start()
    return server
