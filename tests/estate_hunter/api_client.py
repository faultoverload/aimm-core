"""The test client of the engine's API.

The API is a WSGI application, so the tests call it directly: no socket, no port, no
server. The client here is what the web app does - a method, a path, some headers and
maybe a JSON body - and it answers with the status and the JSON, like an HTTP client.
"""

from __future__ import annotations

import io
import json
from typing import Any, Dict, Optional
from urllib.parse import urlencode

from aimm_core.api.app import ApiApp


class Answer:
    """What the API answered."""

    def __init__(self, status: int, headers: Dict[str, str], body: bytes) -> None:
        self.status_code = status
        self.headers = headers
        self.body = body

    def get_json(self) -> Any:
        """The body, as JSON."""
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))

    @property
    def text(self) -> str:
        """The body, as text."""
        return self.body.decode("utf-8")


class Client:
    """The API, called the way a web app calls it."""

    def __init__(self, app: ApiApp) -> None:
        self.app = app

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        json_body: Any = None,
        query: Optional[Dict[str, Any]] = None,
    ) -> Answer:
        """One request.

        The query may be in the path (``"/listings?limit=3"``) or given as the ``query``
        argument; the path wins, because that is how a caller writes it.
        """
        query_string = ""
        if "?" in path:
            path, _, query_string = path.partition("?")
        if query:
            pairs = [(k, str(v)) for k, v in query.items() if str(v) != ""]
            if pairs:
                query_string = urlencode(pairs)
        body = b""
        sent = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            sent["content-type"] = "application/json"
        environ: Dict[str, Any] = {
            "REQUEST_METHOD": method.upper(),
            "PATH_INFO": path,
            "QUERY_STRING": query_string,
            "SERVER_NAME": "testserver",
            "SERVER_PORT": "80",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "wsgi.version": (1, 0),
            "wsgi.url_scheme": "http",
            "wsgi.input": io.BytesIO(body),
            "wsgi.errors": io.BytesIO(),
            "wsgi.multithread": True,
            "wsgi.multiprocess": False,
            "wsgi.run_once": False,
            "CONTENT_LENGTH": str(len(body)),
        }
        for key, value in sent.items():
            environ["HTTP_" + key.upper().replace("-", "_")] = value
        captured: Dict[str, Any] = {}

        def start_response(status: str, response_headers: list, exc_info: Any = None) -> Any:
            captured["status"] = int(str(status).split(" ", 1)[0])
            captured["headers"] = {k.lower(): v for k, v in response_headers}
            return None

        chunks = self.app(environ, start_response)
        if captured.get("headers", {}).get("content-type", "").startswith("text/event-stream"):
            # the event stream never ends: the test takes the first bytes and leaves it
            data = next(iter(chunks), b"")
        else:
            data = b"".join(chunks)
        return Answer(captured.get("status", 0), captured.get("headers", {}), data)

    def get(self, path: str, **kwargs: Any) -> Answer:
        """A GET."""
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> Answer:
        """A POST."""
        return self.request("POST", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> Answer:
        """A DELETE."""
        return self.request("DELETE", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> Answer:
        """A PUT."""
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> Answer:
        """A PATCH."""
        return self.request("PATCH", path, **kwargs)
