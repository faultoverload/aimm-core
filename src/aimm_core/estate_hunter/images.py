"""The local image storage: a durable copy of the photos, on disk.

A source's image URLs expire (Facebook's most of all), and the engine downloads a photo for
the AI at no more than 800 pixels wide without keeping a copy. This module keeps one: it is a
port of the legacy estate-hunter ``src/utils/image_storage.py``, with the legacy caps kept.

The caps (the legacy ones, unchanged):

* at most 10 MB per image (:data:`DEFAULT_MAX_IMAGE_BYTES`);
* at most 10 seconds per download (:data:`DOWNLOAD_TIMEOUT`);
* only image content types are stored;
* no download may reach a private network address (SSRF) -- :func:`safe_image_url` refuses
  a URL whose host is a loopback, private or link-local address, and :func:`resolve_host`
  is checked too, so a name that points inside the network is refused as well.

The store has a size limit of its own (:data:`DEFAULT_MAX_TOTAL_BYTES`): a download that
would push the directory past it is refused, and the files already there are kept.

The root of the store comes from the configuration's ``image_dir``. The copies are
referenced from a listing's ``extras["image_urls_local"]``, and are served at
``/api/v1/listings/{id}/images/{n}``.
"""

from __future__ import annotations

import ipaddress
import logging
import mimetypes
import os
import socket
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence
from urllib.parse import urlparse

__all__ = [
    "DEFAULT_MAX_IMAGE_BYTES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "DOWNLOAD_TIMEOUT",
    "ImageStorage",
    "StorageError",
    "is_private_address",
    "resolve_host",
    "safe_image_url",
]

logger = logging.getLogger(__name__)

# the legacy cap: an image of more than 10 MB is not stored
DEFAULT_MAX_IMAGE_BYTES = 10 * 1024 * 1024
# the legacy timeout: 10 seconds per download
DOWNLOAD_TIMEOUT = 10
# the size of the store itself: 2 GB, which is plenty for the photos of a few thousand
# listings and bounded all the same
DEFAULT_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
# the chunk size the body is written in
CHUNK_SIZE = 8192

# the content types that are stored; the type is what decides, not the extension
IMAGE_CONTENT_TYPES = frozenset(
    {
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/tiff",
        "image/avif",
        "image/svg+xml",
        "image/heic",
        "image/heif",
    }
)

# the extension each content type is stored under
CONTENT_TYPE_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/avif": ".avif",
    "image/svg+xml": ".svg",
    "image/heic": ".heic",
    "image/heif": ".heif",
}


class StorageError(Exception):
    """A local image could not be stored or read."""


class StoredImages(list):
    """The paths of the copies that were stored, with the reasons for the others.

    It is a list, so it reads like one, and it carries the errors of the downloads that
    were skipped: one bad photo must not cost the listing its good ones, but the reason
    is worth keeping.
    """

    def __init__(self, paths: Iterable[str] = (), errors: Optional[Iterable[str]] = None) -> None:
        super().__init__(paths)
        self.errors: List[str] = list(errors or [])


def is_private_address(address: str) -> bool:
    """Whether an IP address is one of ours: private, loopback or link-local.

    The link-local range is included, so the cloud metadata address (169.254.169.254) is
    refused as well.
    """
    try:
        parsed = ipaddress.ip_address(address.strip())
    except ValueError:
        return False
    return bool(
        parsed.is_private
        or parsed.is_loopback
        or parsed.is_link_local
        or parsed.is_reserved
        or parsed.is_multicast
        or parsed.is_unspecified
    )


def resolve_host(host: str) -> List[str]:
    """The addresses a host name resolves to. An empty list when it does not resolve."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return []
    addresses = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str):
            addresses.append(sockaddr[0])
    return addresses


def safe_image_url(url: str) -> bool:
    """Whether a URL may be downloaded: an http(s) URL on a public address.

    A URL whose host is an IP address in a private range is refused, and so is a URL
    whose host *resolves* to one -- a name that points inside the network is exactly
    what the SSRF guard is for. A name that does not resolve at all is allowed: the
    request will fail on its own, and refusing it would break a host whose DNS is
    merely slow.

    ``localhost`` is refused whatever the resolver says: it is a name for the machine
    itself, whatever address that is.
    """
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False

    if host.strip("[]").lower() in ("localhost", "localhost.localdomain"):
        return False

    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        # a name: every address it resolves to must be public
        addresses = resolve_host(host)
        if not addresses:
            return True
        return not any(is_private_address(address) for address in addresses)
    return not is_private_address(host.strip("[]"))


def _sanitise_part(part: str) -> str:
    """A path element that stays a single name: no separators, no ``..``."""
    cleaned = "".join(char for char in part if char.isalnum() or char in "-_.")
    cleaned = cleaned.strip(".")
    return cleaned or "_"


class ImageStorage:
    """The store of local copies of the photos.

    The session is an attribute, so that a test can put a fake one in its place; the
    production path uses ``requests``.
    """

    def __init__(
        self,
        root: os.PathLike[str] | str,
        *,
        max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        timeout: int = DOWNLOAD_TIMEOUT,
        session: Any = None,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_image_bytes = max_image_bytes
        self.max_total_bytes = max_total_bytes
        self.timeout = timeout
        self.session = session
        self.errors: List[str] = []

    # --- the session -------------------------------------------------------------------------

    def _get_session(self) -> Any:
        if self.session is None:
            import requests

            self.session = requests.Session()
        return self.session

    # --- downloading -------------------------------------------------------------------------

    def download_images(
        self,
        source: str,
        item_id: str,
        image_urls: Sequence[str],
        *,
        max_images: int = 0,
    ) -> StoredImages:
        """Download the photos of one listing; the paths of the copies, relative to the root.

        A download that fails (a dead URL, a refused type, an image over the cap) is
        skipped: one bad photo must not cost the listing its good ones. The reasons are
        collected in the ``errors`` of the result, and kept in :attr:`errors` too.
        """
        stored: List[str] = []
        errors: List[str] = []
        for url in image_urls:
            if max_images and len(stored) >= max_images:
                break
            try:
                relative = self._download_one(source, item_id, len(stored), url)
            except StorageError as error:
                errors.append(str(error))
                logger.info("Image not stored: %s", error)
                continue
            if relative:
                stored.append(relative)
        self.errors.extend(errors)
        return StoredImages(stored, errors)

    def _download_one(self, source: str, item_id: str, index: int, url: str) -> Optional[str]:
        if not safe_image_url(url):
            raise StorageError(f"refused URL (not public or not http): {url}")

        if self.total_bytes() >= self.max_total_bytes:
            raise StorageError(f"the image store is full ({self.max_total_bytes} bytes)")

        session = self._get_session()
        try:
            response = session.get(url, timeout=self.timeout, stream=True)
            response.raise_for_status()
        except StorageError:
            raise
        except Exception as error:  # a network error of any kind
            raise StorageError(f"download failed for {url}: {error}") from error

        headers = {str(k).lower(): str(v) for k, v in getattr(response, "headers", {}).items()}
        content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type not in IMAGE_CONTENT_TYPES:
            raise StorageError(f"not an image ({content_type or 'no content type'}): {url}")

        declared = headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > self.max_image_bytes:
            raise StorageError(f"image over the cap ({declared} bytes): {url}")

        extension = (
            CONTENT_TYPE_EXTENSIONS.get(content_type)
            or mimetypes.guess_extension(content_type)
            or ".bin"
        )
        relative = f"{_sanitise_part(source)}/{_sanitise_part(item_id)}/{index}{extension}"
        destination = self.root / relative

        # the body is measured while it is written: the content length is not trusted
        written = 0
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with open(destination, "wb") as handle:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > self.max_image_bytes:
                        raise StorageError(f"image over the cap: {url}")
                    handle.write(chunk)
        except StorageError:
            destination.unlink(missing_ok=True)
            raise
        except Exception as error:
            destination.unlink(missing_ok=True)
            raise StorageError(f"could not write {url}: {error}") from error

        if written == 0:
            destination.unlink(missing_ok=True)
            raise StorageError(f"empty image: {url}")

        # the store has a limit of its own: a copy that would push it past the limit is
        # refused, and the files already there are kept
        if self.total_bytes() > self.max_total_bytes:
            destination.unlink(missing_ok=True)
            raise StorageError(f"the image store is full ({self.max_total_bytes} bytes): {url}")
        return relative

    def attach_to_extras(
        self,
        source: str,
        item_id: str,
        image_urls: Sequence[str],
        extras: Optional[Dict[str, Any]] = None,
        *,
        max_images: int = 0,
    ) -> Dict[str, Any]:
        """The extras of a listing, with the local copies of its photos added.

        The remote URLs stay in the extras: they are what a source says, and they are
        useful until they expire. ``image_urls_local`` holds the copies that do not
        expire.
        """
        updated = dict(extras or {})
        stored = self.download_images(source, item_id, image_urls, max_images=max_images)
        if stored:
            updated["image_urls_local"] = stored
        updated.setdefault("image_urls", list(image_urls))
        return updated

    # --- reading ----------------------------------------------------------------------------

    def resolve_path(self, relative: str) -> Path:
        """The path of a stored file, checked to be inside the store."""
        candidate = (self.root / relative).resolve()
        root = self.root.resolve()
        if candidate != root and root not in candidate.parents:
            raise StorageError(f"path outside the image store: {relative}")
        if not candidate.is_file():
            raise StorageError(f"no such image: {relative}")
        return candidate

    def read(self, relative: str) -> bytes:
        """The bytes of a stored file."""
        try:
            return self.resolve_path(relative).read_bytes()
        except OSError as error:
            raise StorageError(f"could not read {relative}: {error}") from error

    def content_type(self, relative: str) -> str:
        """The content type of a stored file, from its extension.

        Only the image types are named: the store holds photos, and a file that is not
        one is served as an opaque blob rather than as something a browser might render.
        """
        suffix = Path(relative).suffix.lower()
        for content_type, extension in CONTENT_TYPE_EXTENSIONS.items():
            if suffix == extension:
                return content_type
        return "application/octet-stream"

    # --- the size of the store ---------------------------------------------------------------

    def total_bytes(self) -> int:
        """How many bytes the store holds."""
        return sum(path.stat().st_size for path in self.root.rglob("*") if path.is_file())

    def get_storage_stats(self) -> Dict[str, Any]:
        """The size of the store: the images, the bytes, and the split per source."""
        per_source: Dict[str, Dict[str, int]] = {}
        total_images = 0
        total_bytes = 0
        if not self.root.is_dir():
            return {"total_images": 0, "total_bytes": 0, "per_source": {}}
        for source_dir in self.root.iterdir():
            if not source_dir.is_dir():
                continue
            count = 0
            size = 0
            for path in source_dir.rglob("*"):
                if path.is_file():
                    count += 1
                    size += path.stat().st_size
            if count:
                per_source[source_dir.name] = {"count": count, "bytes": size}
                total_images += count
                total_bytes += size
        return {
            "total_images": total_images,
            "total_bytes": total_bytes,
            "per_source": per_source,
        }

    # --- cleaning ---------------------------------------------------------------------------

    def remove_listing(self, source: str, item_id: str) -> int:
        """Remove the copies of one listing; how many files were removed."""
        directory = self.root / _sanitise_part(source) / _sanitise_part(item_id)
        if not directory.is_dir():
            return 0
        removed = 0
        for path in directory.rglob("*"):
            if path.is_file():
                path.unlink()
                removed += 1
        # the deepest directories first, so the listing's own directory goes too
        for path in sorted(directory.rglob("*"), key=lambda item: len(item.parts), reverse=True):
            if path.is_dir():
                path.rmdir()
        directory.rmdir()
        return removed

    def purge_all(self) -> int:
        """Remove every copy; how many files were removed."""
        removed = 0
        if self.root.is_dir():
            for path in self.root.rglob("*"):
                if path.is_file():
                    path.unlink()
                    removed += 1
        return removed
