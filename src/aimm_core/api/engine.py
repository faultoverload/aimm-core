"""Mounting the API on the engine.

The API runs inside the engine process, on a port of the internal Docker network. It
uses the engine's own database connection, so that the engine stays the only writer of
the file: the API writes the user's actions and the watchlist through the same
connection, and reads through it too.

The port and the token come from the environment, so that the compose file is the only
place they are written down:

``AIMM_API_PORT``
    the port the API listens on (8787 by default); ``0`` or empty means "do not serve
    the API";
``AIMM_API_TOKEN_PATH``
    where the service token lives (``/run/secrets/engine-token`` by default);
``AIMM_API_HOST``
    the address it listens on (``0.0.0.0`` by default: the other containers of the
    network reach it, and the network is the boundary).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

from .app import DEFAULT_HOST, DEFAULT_PORT, ApiApp, create_app, serve
from .auth import DEFAULT_TOKEN_PATH

__all__ = [
    "DEFAULT_PORT",
    "DEFAULT_TOKEN_PATH",
    "ApiApp",
    "api_port",
    "mount_api",
]

logger = logging.getLogger("aimm.api")

# the environment variable that says on which port the API listens
PORT_ENV = "AIMM_API_PORT"
# the environment variable that says where the service token lives
TOKEN_PATH_ENV = "AIMM_API_TOKEN_PATH"
# the environment variable that says on which address the API listens
HOST_ENV = "AIMM_API_HOST"


def api_port(default: int = DEFAULT_PORT) -> Optional[int]:
    """The port the API listens on, None when it should not serve at all.

    ``AIMM_API_PORT=0`` (or an empty value) turns the API off: a host that does not
    want the API does not have to remove the code.
    """
    raw = os.environ.get(PORT_ENV, "").strip()
    if not raw:
        return default
    try:
        port = int(raw)
    except ValueError:
        logger.warning("%s is not a port (%r): the API is not served.", PORT_ENV, raw)
        return None
    if port <= 0:
        return None
    return port


def mount_api(engine: Any) -> Optional[Any]:
    """Serve the API beside the engine; None when the API is not served.

    The engine's own connection is used, so that the API and the engine are one writer
    of the database file.
    """
    port = api_port()
    if port is None:
        return None
    host = os.environ.get(HOST_ENV, "").strip() or DEFAULT_HOST
    token_path = os.environ.get(TOKEN_PATH_ENV, "").strip() or DEFAULT_TOKEN_PATH
    try:
        connection = engine.store.product_connection()
    except Exception as e:
        logger.warning("The API is not served: the engine's database is not ready (%s).", e)
        return None
    app = create_app(
        db_path=str(getattr(engine.store, "path", "")),
        token_path=token_path,
        connection=connection,
    )
    return serve(app, host=host, port=port)
