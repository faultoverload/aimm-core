"""The service token: how the web app proves it may talk to the engine.

The engine's API listens on the internal Docker network only; nobody else reaches it.
The one thing that does is the web app, and it proves itself with a bearer token that
lives in a file on disk (A1 section 3f, the aimm-mcp pattern):

* the file is read from a path (``/run/secrets/engine-token`` by default);
* the file must not be readable by others (mode 0600) - a token in a world-readable file
  is a token in every process on the machine;
* the comparison is constant time, so that the time the answer takes does not say how
  much of the token was right.

The token may also come from the environment (``AIMM_ENGINE_TOKEN``), for a local run.
"""

from __future__ import annotations

import hmac
import os
import stat
from pathlib import Path
from typing import Optional, Tuple

from .errors import ApiError

__all__ = [
    "DEFAULT_TOKEN_ENV",
    "DEFAULT_TOKEN_PATH",
    "ServiceToken",
    "load_token",
]

# where the token file is, in the container
DEFAULT_TOKEN_PATH = "/run/secrets/engine-token"
# where the token may come from, for a local run without a secret file
DEFAULT_TOKEN_ENV = "AIMM_ENGINE_TOKEN"


def load_token(
    path: Optional[str] = None, *, env_var: str = DEFAULT_TOKEN_ENV
) -> Tuple[Optional[str], str]:
    """The token, from the environment or from the file, and why there is none.

    A file that is missing, empty or readable by others yields no token: the API then
    refuses every request but the health check, which is what a misconfigured secret
    mount should do.

    The reason is returned as well, so that the operator can be told what is wrong with
    the secret instead of only that it did not work.
    """
    from_env = os.environ.get(env_var, "").strip()
    if from_env:
        return from_env, ""
    if path is None:
        return None, "no token file is configured"
    file = Path(path)
    try:
        mode = file.stat().st_mode
    except OSError:
        return None, f"the token file {path} is not there"
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        # readable or writable by others: not a secret any more
        return None, f"the token file {path} has permissions that let others read it"
    try:
        text = file.read_text(encoding="utf-8").strip()
    except OSError as e:
        return None, f"the token file {path} cannot be read ({e.strerror})"
    if not text:
        return None, f"the token file {path} is empty"
    return text, ""


class ServiceToken:
    """The token the API checks against.

    It is read once, when the API starts, and kept in memory: the file is a secret, and
    reading it on every request would be a way to find out whether it changed.
    """

    def __init__(self, token: Optional[str], *, reason: str = "") -> None:
        self.token = token or ""
        self.reason = reason

    @classmethod
    def load(
        cls, path: Optional[str] = None, *, env_var: str = DEFAULT_TOKEN_ENV
    ) -> "ServiceToken":
        """The token from the file (or the environment), read once."""
        token, reason = load_token(path, env_var=env_var)
        return cls(token, reason=reason)

    @property
    def configured(self) -> bool:
        """Whether a token was found at all."""
        return bool(self.token)

    def check(self, presented: Optional[str]) -> None:
        """Raise when the presented token is not the right one.

        The comparison is constant time: a byte-by-byte comparison that stops at the
        first difference says how much of the token was right.
        """
        if not self.token:
            raise ApiError(
                "unauthorized",
                "The engine's service token is not configured: no request is accepted."
                + (f" ({self.reason})" if self.reason else ""),
            )
        if not presented:
            raise ApiError("unauthorized", "A bearer token is required.")
        if not hmac.compare_digest(self.token, presented):
            raise ApiError("unauthorized", "The bearer token is not the right one.")
