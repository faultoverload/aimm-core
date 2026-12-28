"""The API served for real: over a socket, and mounted on the engine.

The route tests call the WSGI application directly. These tests do the other half: they
serve it over a socket (so that the server itself, the headers and the stream are
exercised) and they mount it on an engine (so that the engine's own connection is the
one the API writes through).

No network is touched: the server listens on the loopback address, in this process.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest

from aimm_core.estate_hunter.migrations import apply_migrations
from aimm_core.estate_hunter.repository import Repository

TOKEN = "service-token-for-the-tests"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A database file with the product schema in it."""
    path = tmp_path / "eh.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    apply_migrations(conn)
    conn.close()
    return path


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    """The service token, in a file with the mode the plan asks for (0600)."""
    path = tmp_path / "engine-token"
    path.write_text(TOKEN + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _free_port() -> int:
    """A port nobody listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _get(url: str, token: str = "") -> Tuple[int, Dict[str, Any]]:
    """One request, with urllib; (the status, the JSON)."""
    request = urllib.request.Request(url)  # noqa: S310 - the URL is this process's server
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        # the URL is the loopback address of this process's own server
        with urllib.request.urlopen(request, timeout=5) as answer:  # noqa: S310
            body = answer.read().decode("utf-8")
            return answer.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        return e.code, json.loads(body) if body else {}


class TestTheServer:
    def test_the_api_answers_over_a_socket(self, db_path: Path, token_file: Path) -> None:
        from aimm_core.api.app import create_app, serve

        app = create_app(db_path=str(db_path), token_path=str(token_file))
        server = serve(app, host="127.0.0.1", port=_free_port())
        try:
            port = server.server_port
            status, body = _get(f"http://127.0.0.1:{port}/api/v1/health")
            assert status == 200
            assert body["ok"] is True
            status, body = _get(f"http://127.0.0.1:{port}/api/v1/listings", TOKEN)
            assert status == 200
            assert body["total"] == 0
        finally:
            server.shutdown()

    def test_the_api_refuses_a_request_without_the_token(
        self, db_path: Path, token_file: Path
    ) -> None:
        from aimm_core.api.app import create_app, serve

        app = create_app(db_path=str(db_path), token_path=str(token_file))
        server = serve(app, host="127.0.0.1", port=_free_port())
        try:
            port = server.server_port
            status, body = _get(f"http://127.0.0.1:{port}/api/v1/listings")
            assert status == 401
            assert body["error"]["code"] == "unauthorized"
        finally:
            server.shutdown()

    def test_a_write_over_a_socket_reaches_the_database(
        self, db_path: Path, token_file: Path
    ) -> None:
        from aimm_core.api.app import create_app, serve

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        repo = Repository(conn)
        repo.add_hunt("estate-sale", "Estate sale", tenant="estate-sale")
        repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:1",
            url="https://peoplesonlineauctions.com/1",
            title="A thing",
        )
        conn.close()

        app = create_app(db_path=str(db_path), token_path=str(token_file))
        server = serve(app, host="127.0.0.1", port=_free_port())
        try:
            port = server.server_port
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/listings/peoples:1/thumbs",
                data=json.dumps({"thumb": "up"}).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {TOKEN}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            # the URL is the loopback address of this process's own server
            with urllib.request.urlopen(request, timeout=5) as answer:  # noqa: S310
                assert answer.status == 201
        finally:
            server.shutdown()
        conn = sqlite3.connect(db_path)
        rows = conn.execute("SELECT action FROM user_actions").fetchall()
        conn.close()
        assert [row[0] for row in rows] == ["interest"]


class TestTheEngine:
    def test_the_api_is_mounted_on_the_engine(
        self, db_path: Path, token_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The API is served beside the engine, on the port the environment names."""
        from aimm_core.api import engine as api_engine

        conn = sqlite3.connect(db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        apply_migrations(conn)

        class _Store:
            path = str(db_path)

            def product_connection(self) -> sqlite3.Connection:
                return conn

        class _Engine:
            store = _Store()

        port = _free_port()
        monkeypatch.setenv("AIMM_API_HOST", "127.0.0.1")
        monkeypatch.setenv("AIMM_API_TOKEN_PATH", str(token_file))
        monkeypatch.setenv("AIMM_API_PORT", str(port))
        server = api_engine.mount_api(_Engine())
        assert server is not None
        try:
            status, body = _get(f"http://127.0.0.1:{port}/api/v1/health")
            assert status == 200
            assert body["ok"] is True
            # the API writes through the engine's own connection
            status, _ = _get(f"http://127.0.0.1:{port}/api/v1/listings", TOKEN)
            assert status == 200
        finally:
            server.shutdown()
            conn.close()

    def test_the_api_can_be_turned_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from aimm_core.api import engine as api_engine

        monkeypatch.setenv("AIMM_API_PORT", "0")
        assert api_engine.api_port() is None

    def test_the_api_port_comes_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from aimm_core.api import engine as api_engine

        monkeypatch.setenv("AIMM_API_PORT", "9999")
        assert api_engine.api_port() == 9999

    def test_a_port_that_is_not_a_number_turns_the_api_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from aimm_core.api import engine as api_engine

        monkeypatch.setenv("AIMM_API_PORT", "not a port")
        assert api_engine.api_port() is None

    def test_the_api_writes_through_the_engine_connection(
        self, db_path: Path, token_file: Path
    ) -> None:
        """The engine's connection is the one the API uses: one writer, one file."""
        from aimm_core.api.app import create_app

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        repo = Repository(conn)
        repo.add_hunt("estate-sale", "Estate sale", tenant="estate-sale")
        repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:1",
            url="https://peoplesonlineauctions.com/1",
            title="A thing",
        )
        # the API is given the engine's own connection
        app = create_app(db_path=str(db_path), token_path=str(token_file), connection=conn)
        from tests.estate_hunter.api_client import Client

        client = Client(app)
        answer = client.post(
            "/api/v1/listings/peoples:1/thumbs",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json_body={"thumb": "up"},
        )
        assert answer.status_code == 201
        # the row is in the engine's connection
        rows = conn.execute("SELECT action FROM user_actions").fetchall()
        assert [row[0] for row in rows] == ["interest"]
        conn.close()
