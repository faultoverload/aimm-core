"""The engine's HTTP API.

The API is the only way into the product tables from outside the engine (A1 section 3f).
The web app must not read the engine's SQLite file: two writers corrupt a database. So
everything the viewer shows comes through these routes, and the JSON they return stays
compatible with what the viewer reads today, so that the viewer becomes a client swap.

The pieces:

* :mod:`aimm_core.api.app` - the WSGI application, and the server that runs it;
* :mod:`aimm_core.api.routes` - the routes, over the repository;
* :mod:`aimm_core.api.serializers` - the rows, as the JSON the frontend reads;
* :mod:`aimm_core.api.errors` - one shape for every failure;
* :mod:`aimm_core.api.auth` - the service token;
* :mod:`aimm_core.api.events` - the run progress, as a stream;
* :mod:`aimm_core.api.http` - the little HTTP layer the routes are built on.
"""

from __future__ import annotations

from .app import ApiApp, create_app, serve
from .auth import DEFAULT_TOKEN_PATH, ServiceToken
from .errors import ApiError
from .events import Event, EventBus

__all__ = [
    "DEFAULT_TOKEN_PATH",
    "ApiApp",
    "ApiError",
    "Event",
    "EventBus",
    "ServiceToken",
    "create_app",
    "serve",
]
