"""The local image storage: a durable copy of the photos, on disk.

The image fibroblast URLs of a source expire (Facebook's especially), so the engine keeps a
copy of every photo it looked at. This module is a port of the legacy estate-hunter
``src/utils/image_storage.py``, with the caps of the legacy code kept:

* at most 10 MB per image;
* at most 10 seconds per download;
* only image content types are stored;
* no download may reach a private network address (SSRF).

The root of the store comes from the configuration's ``image_dir``; the copies are
referenced from a listing's ``extras["image_urls_local"]``.

The tests never touch the network: the downloader is injected.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from aimm_core.estate_hunter.images import (
    DEFAULT_MAX_IMAGE_BYTES,
    DEFAULT_MAX_TOTAL_BYTES,
    DOWNLOAD_TIMEOUT,
    ImageStorage,
    StorageError,
    is_private_address,
    safe_image_url,
)


class FakeResponse:
    """The little of ``requests.Response`` the storage uses."""

    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: Optional[Dict[str, str]] = None,
        content: bytes = b"",
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self.content = content
        self._chunks = [content]

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size: int = 8192) -> Iterator[bytes]:
        """The body, in one piece: the fake has no real stream."""
        del chunk_size
        yield from self._chunks

    def __enter__(self) -> "FakeResponse":
        """The fake is its own context manager."""
        return self

    def __exit__(self, *args: Any) -> None:
        """Nothing to close."""
        return None


class FakeSession:
    """A ``requests.Session`` that answers from a table of URLs."""

    def __init__(self, responses: Dict[str, FakeResponse]) -> None:
        self.responses = responses
        self.calls: List[Tuple[str, float]] = []

    def get(
        self, url: str, timeout: float = 0, stream: bool = False, **kwargs: Any
    ) -> FakeResponse:
        """The answer for the URL: the one in the table, or a 404."""
        del stream, kwargs
        self.calls.append((url, timeout))
        if url not in self.responses:
            return FakeResponse(status_code=404)
        return self.responses[url]

    def __enter__(self) -> "FakeSession":
        """The fake is its own context manager."""
        return self

    def __exit__(self, *args: Any) -> None:
        """Nothing to close."""
        return None


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 32


@pytest.fixture
def storage(tmp_path: Path) -> ImageStorage:
    return ImageStorage(tmp_path / "images")


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The names in this module resolve to a public address.

    The sandbox's own DNS answers every unknown name with a private address, so the
    SSRF guard would refuse every download; the tests say what the names point at
    instead of asking the resolver.
    """
    monkeypatch.setattr(
        "aimm_core.estate_hunter.images.resolve_host", lambda host: ["93.184.216.34"]
    )


class TestLimits:
    def test_the_caps_are_the_legacy_ones(self) -> None:
        # the legacy ImageStorage: a 10 MB cap and a 10 second timeout
        assert DEFAULT_MAX_IMAGE_BYTES == 10 * 1024 * 1024
        assert DOWNLOAD_TIMEOUT == 10

    def test_an_image_over_the_cap_is_not_stored(self, storage: ImageStorage) -> None:
        session = FakeSession(
            {
                "https://example.test/big.jpg": FakeResponse(
                    headers={
                        "content-type": "image/jpeg",
                        "content-length": str(11 * 1024 * 1024),
                    },
                    content=JPEG,
                )
            }
        )
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images("peoples", "LOT-1", ["https://example.test/big.jpg"])

        assert stored == []
        assert list(storage.root.rglob("*.jpg")) == []

    def test_an_image_under_the_cap_is_stored(self, storage: ImageStorage) -> None:
        session = FakeSession(
            {
                "https://example.test/ok.jpg": FakeResponse(
                    headers={"content-type": "image/jpeg", "content-length": "12"},
                    content=JPEG,
                )
            }
        )
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images("peoples", "LOT-1", ["https://example.test/ok.jpg"])

        assert stored == ["peoples/LOT-1/0.jpg"]
        assert (storage.root / "peoples" / "LOT-1" / "0.jpg").read_bytes() == JPEG

    def test_a_body_over_the_cap_is_cut_off_even_without_a_content_length(
        self, storage: ImageStorage
    ) -> None:
        # the size cannot be trusted: the body itself is measured while it is written
        session = FakeSession(
            {
                "https://example.test/huge.jpg": FakeResponse(
                    headers={"content-type": "image/jpeg"},
                    content=JPEG * 4,
                )
            }
        )
        storage.session = session  # type: ignore[assignment]
        storage.max_image_bytes = 64

        stored = storage.download_images("peoples", "LOT-1", ["https://example.test/huge.jpg"])

        assert stored == []
        assert list(storage.root.rglob("*.jpg")) == []

    def test_the_download_timeout_is_the_legacy_ten_seconds(self, storage: ImageStorage) -> None:
        session = FakeSession(
            {"https://example.test/ok.jpg": FakeResponse(headers={"content-type": "image/jpeg"})}
        )
        storage.session = session  # type: ignore[assignment]

        storage.download_images("peoples", "LOT-1", ["https://example.test/ok.jpg"])

        assert session.calls[0][1] == DOWNLOAD_TIMEOUT


class TestContentTypes:
    def test_a_non_image_content_type_is_refused(self, storage: ImageStorage) -> None:
        session = FakeSession(
            {
                "https://example.test/page.html": FakeResponse(
                    headers={"content-type": "text/html"},
                    content=b"<html>nope</html>",
                )
            }
        )
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images("peoples", "LOT-1", ["https://example.test/page.html"])

        assert stored == []
        assert list(storage.root.rglob("*")) == []

    def test_a_missing_content_type_is_refused(self, storage: ImageStorage) -> None:
        session = FakeSession({"https://example.test/x": FakeResponse(content=JPEG)})
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images("peoples", "LOT-1", ["https://example.test/x"])

        assert stored == []

    def test_a_png_is_stored_as_a_png(self, storage: ImageStorage) -> None:
        session = FakeSession(
            {
                "https://example.test/a.png": FakeResponse(
                    headers={"content-type": "image/png"}, content=PNG
                )
            }
        )
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images("peoples", "LOT-1", ["https://example.test/a.png"])

        assert stored == ["peoples/LOT-1/0.png"]

    def test_the_extension_follows_the_content_type(self, storage: ImageStorage) -> None:
        # the legacy code always wrote .jpg; here the extension follows the type, so a
        # browser is not told a PNG is a JPEG
        session = FakeSession(
            {
                "https://example.test/a.jpg": FakeResponse(
                    headers={"content-type": "image/webp"}, content=b"webp"
                )
            }
        )
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images("peoples", "LOT-1", ["https://example.test/a.jpg"])

        assert stored == ["peoples/LOT-1/0.webp"]


class TestSsrf:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/x.jpg",
            "http://localhost/x.jpg",
            "http://10.0.0.5/x.jpg",
            "http://192.168.1.1/x.jpg",
            "http://172.16.0.1/x.jpg",
            "http://[::1]/x.jpg",
            "http://169.254.169.254/latest/meta-data",
        ],
    )
    def test_a_private_address_is_refused(self, url: str) -> None:
        assert safe_image_url(url) is False

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.test/x.jpg",
            "http://93.184.216.34/x.jpg",
            "https://cdn.example.test:8443/x.jpg",
        ],
    )
    def test_a_public_address_is_allowed(self, url: str, monkeypatch: pytest.MonkeyPatch) -> None:
        # the name is checked by what it resolves to; the sandbox's own DNS is not
        # consulted, so the test says what the name points at
        monkeypatch.setattr(
            "aimm_core.estate_hunter.images.resolve_host", lambda host: ["93.184.216.34"]
        )
        assert safe_image_url(url) is True

    def test_a_private_host_resolving_to_a_private_address_is_refused(
        self, storage: ImageStorage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the name resolves to an internal address: the download is refused
        monkeypatch.setattr(
            "aimm_core.estate_hunter.images.resolve_host", lambda host: ["10.1.2.3"]
        )
        session = FakeSession(
            {
                "http://images.internal.test/x.jpg": FakeResponse(
                    headers={"content-type": "image/jpeg"}
                )
            }
        )
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images("peoples", "LOT-1", ["http://images.internal.test/x.jpg"])

        assert stored == []
        assert session.calls == []

    def test_a_non_http_scheme_is_refused(self) -> None:
        assert safe_image_url("file:///etc/passwd") is False
        assert safe_image_url("ftp://example.test/x.jpg") is False

    def test_is_private_address_knows_the_private_ranges(self) -> None:
        assert is_private_address("127.0.0.1") is True
        assert is_private_address("10.1.2.3") is True
        assert is_private_address("172.20.1.1") is True
        assert is_private_address("172.32.1.1") is False
        assert is_private_address("8.8.8.8") is False
        assert is_private_address("::1") is True
        assert is_private_address("fd00::1") is True
        assert is_private_address("2606:4700::1111") is False


class TestLayout:
    def test_the_layout_is_source_then_item_then_the_index(self, storage: ImageStorage) -> None:
        session = FakeSession(
            {
                "https://example.test/0.jpg": FakeResponse(
                    headers={"content-type": "image/jpeg"}, content=JPEG
                ),
                "https://example.test/1.jpg": FakeResponse(
                    headers={"content-type": "image/jpeg"}, content=JPEG
                ),
            }
        )
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images(
            "peoples", "LOT-1", ["https://example.test/0.jpg", "https://example.test/1.jpg"]
        )

        assert stored == ["peoples/LOT-1/0.jpg", "peoples/LOT-1/1.jpg"]

    def test_the_root_comes_from_the_configuration(self, tmp_path: Path) -> None:
        configured = tmp_path / "elsewhere" / "photos"
        storage = ImageStorage(configured)

        assert storage.root == configured
        assert configured.is_dir()

    def test_the_stored_path_stays_inside_the_root(self, tmp_path: Path) -> None:
        # a source or item id with a path in it must not escape the root
        storage = ImageStorage(tmp_path / "images")
        session = FakeSession(
            {
                "https://example.test/x.jpg": FakeResponse(
                    headers={"content-type": "image/jpeg"}, content=JPEG
                )
            }
        )
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images("peoples", "../../escape", ["https://example.test/x.jpg"])

        assert stored
        for relative in stored:
            assert (storage.root / relative).resolve().is_relative_to(storage.root.resolve())

    def test_the_extras_of_a_listing_carry_the_local_paths(self, storage: ImageStorage) -> None:
        session = FakeSession(
            {
                "https://example.test/a.jpg": FakeResponse(
                    headers={"content-type": "image/jpeg"}, content=JPEG
                )
            }
        )
        storage.session = session  # type: ignore[assignment]

        extras = storage.attach_to_extras(
            "peoples", "LOT-1", ["https://example.test/a.jpg"], {"source": "peoples"}
        )

        assert extras["image_urls_local"] == ["peoples/LOT-1/0.jpg"]
        # the original extras are kept
        assert extras["source"] == "peoples"


class TestDirectoryLimit:
    def test_the_store_stops_growing_past_its_limit(self, tmp_path: Path) -> None:
        storage = ImageStorage(tmp_path / "images")
        # the store holds one copy of 36 bytes; the limit is that one copy, so the
        # second download does not fit
        storage.max_total_bytes = len(JPEG)
        session = FakeSession(
            {
                "https://example.test/a.jpg": FakeResponse(
                    headers={"content-type": "image/jpeg"}, content=JPEG
                )
            }
        )
        storage.session = session  # type: ignore[assignment]

        storage.download_images("peoples", "LOT-1", ["https://example.test/a.jpg"])
        first = storage.total_bytes()
        assert first > 0

        # the next download does not fit: it is refused, and the store is left alone
        stored = storage.download_images("peoples", "LOT-2", ["https://example.test/a.jpg"])

        assert stored == []
        assert storage.total_bytes() == first

    def test_the_limit_is_checked_before_the_download(self, tmp_path: Path) -> None:
        storage = ImageStorage(tmp_path / "images")
        storage.max_total_bytes = 0
        session = FakeSession(
            {
                "https://example.test/a.jpg": FakeResponse(
                    headers={"content-type": "image/jpeg"}, content=JPEG
                )
            }
        )
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images("peoples", "LOT-1", ["https://example.test/a.jpg"])

        assert stored == []
        assert session.calls == []

    def test_the_default_total_limit_is_set(self, tmp_path: Path) -> None:
        storage = ImageStorage(tmp_path / "images")

        assert storage.max_total_bytes == DEFAULT_MAX_TOTAL_BYTES


class TestStats:
    def test_the_stats_count_the_images_and_the_bytes(self, tmp_path: Path) -> None:
        storage = ImageStorage(tmp_path / "images")
        (storage.root / "peoples" / "LOT-1").mkdir(parents=True)
        (storage.root / "peoples" / "LOT-1" / "0.jpg").write_bytes(JPEG)

        stats = storage.get_storage_stats()

        assert stats["total_images"] == 1
        assert stats["total_bytes"] == len(JPEG)
        assert stats["per_source"]["peoples"]["count"] == 1

    def test_the_stats_of_an_empty_store(self, tmp_path: Path) -> None:
        storage = ImageStorage(tmp_path / "images")

        stats = storage.get_storage_stats()

        assert stats["total_images"] == 0
        assert stats["total_bytes"] == 0
        assert stats["per_source"] == {}


class TestErrors:
    def test_a_failed_download_is_skipped_not_fatal(self, storage: ImageStorage) -> None:
        session = FakeSession(
            {
                "https://example.test/gone.jpg": FakeResponse(status_code=404),
                "https://example.test/ok.jpg": FakeResponse(
                    headers={"content-type": "image/jpeg"}, content=JPEG
                ),
            }
        )
        storage.session = session  # type: ignore[assignment]

        stored = storage.download_images(
            "peoples", "LOT-1", ["https://example.test/gone.jpg", "https://example.test/ok.jpg"]
        )

        assert stored == ["peoples/LOT-1/0.jpg"]

    def test_the_errors_are_reported(self, tmp_path: Path) -> None:
        storage = ImageStorage(tmp_path / "images")
        session = FakeSession({"https://example.test/gone.jpg": FakeResponse(status_code=404)})
        storage.session = session  # type: ignore[assignment]

        result = storage.download_images("peoples", "LOT-1", ["https://example.test/gone.jpg"])

        assert result == []
        assert result.errors  # type: ignore[attr-defined]
        assert "404" in result.errors[0]  # type: ignore[attr-defined]


class TestReadPath:
    def test_a_local_path_is_read_back(self, storage: ImageStorage) -> None:
        (storage.root / "peoples" / "LOT-1").mkdir(parents=True)
        (storage.root / "peoples" / "LOT-1" / "0.jpg").write_bytes(JPEG)

        assert storage.read("peoples/LOT-1/0.jpg") == JPEG

    def test_a_path_outside_the_store_is_refused(
        self, storage: ImageStorage, tmp_path: Path
    ) -> None:
        outside = tmp_path / "secret.txt"
        outside.write_bytes(b"secret")

        with pytest.raises(StorageError):
            storage.read("../secret.txt")

    def test_a_missing_file_is_refused(self, storage: ImageStorage) -> None:
        with pytest.raises(StorageError):
            storage.read("peoples/LOT-1/nope.jpg")

    def test_the_content_type_of_a_stored_file_is_guessed(self, storage: ImageStorage) -> None:
        (storage.root / "peoples" / "LOT-1").mkdir(parents=True)
        (storage.root / "peoples" / "LOT-1" / "0.jpg").write_bytes(JPEG)

        assert storage.content_type("peoples/LOT-1/0.jpg") == "image/jpeg"
        assert storage.content_type("peoples/LOT-1/0.png") == "image/png"
        assert storage.content_type("peoples/LOT-1/0.txt") == "application/octet-stream"


class TestCleanup:
    def test_the_images_of_a_listing_are_removed(self, storage: ImageStorage) -> None:
        (storage.root / "peoples" / "LOT-1").mkdir(parents=True)
        (storage.root / "peoples" / "LOT-1" / "0.jpg").write_bytes(JPEG)

        removed = storage.remove_listing("peoples", "LOT-1")

        assert removed == 1
        assert not (storage.root / "peoples" / "LOT-1").exists()

    def test_removing_a_listing_without_images_is_harmless(self, storage: ImageStorage) -> None:
        assert storage.remove_listing("peoples", "LOT-9") == 0
