"""The engine's HTTP API: the routes, the service token and the write path.

The API is the only way into the product tables from outside the engine (A1 section 3f).
The web app must not read the engine's SQLite file: two writers corrupt it. So everything
the viewer shows today comes through these routes, and the JSON they return has to stay
compatible with the viewer that reads it now.

Every test here runs against a temporary database and a temporary token file. No network,
no real credentials.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest

from aimm_core.estate_hunter.migrations import apply_migrations
from aimm_core.estate_hunter.repository import Repository

from .api_client import Client

TOKEN = "service-token-for-the-tests"


# --- the fixtures ---------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A database file with the product schema in it."""
    path = tmp_path / "eh.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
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


@pytest.fixture
def repo(db_path: Path) -> Iterator[Repository]:
    """A repository on the test database, for the fixtures to write through."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    yield Repository(conn)
    conn.close()


@pytest.fixture
def client(db_path: Path, token_file: Path) -> Iterator[Client]:
    """A test client for the API, with the service token accepted."""
    from aimm_core.api.app import create_app

    app = create_app(db_path=str(db_path), token_path=str(token_file))
    yield Client(app)


@pytest.fixture
def auth() -> Dict[str, str]:
    """The header every endpoint but /health needs."""
    return {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def hunt(repo: Repository) -> str:
    """A hunt, written through the repository.

    The listings, the rules and the runs all point at a hunt, and the foreign keys hold:
    the hunt has to be there before they are. Every test gets one, so that a test can
    write a listing without thinking about the hunt first.
    """
    repo.add_hunt("estate-sale", "Estate sale", tenant="estate-sale")
    return "estate-sale"


@pytest.fixture
def listing(repo: Repository) -> Dict[str, Any]:
    """One listing, written through the repository."""
    # the listing belongs to a hunt, and the hunt has to exist first
    repo.add_hunt("estate-sale", "Estate sale", tenant="estate-sale")
    return repo.upsert_listing(
        source_id="peoples",
        source_listing_id="peoples:LOT-4471",
        url="https://peoplesonlineauctions.com/LOT-4471",
        title="Used MacBook Pro 14 16GB 512GB",
        hunt_id="estate-sale",
        description="A good laptop with a charger",
        price=1150.0,
        currency="USD",
        end_time=time.time() + 3600,
        distance_miles=12.4,
        pickup_address="1 Main St, Fairfax VA",
        images=["https://example.invalid/1.jpg"],
        raw={"bid_count": 3, "pickup_address": "1 Main St, Fairfax VA"},
    )


# --- the token -------------------------------------------------------------------------------


class TestAuth:
    def test_health_is_open(self, client: Client) -> None:
        answer = client.get("/api/v1/health")
        assert answer.status_code == 200

    def test_a_request_without_a_token_is_refused(self, client: Client) -> None:
        answer = client.get("/api/v1/listings")
        assert answer.status_code == 401
        assert answer.get_json()["error"]["code"] == "unauthorized"

    def test_a_request_with_a_bad_token_is_refused(self, client: Client) -> None:
        answer = client.get("/api/v1/listings", headers={"Authorization": "Bearer wrong"})
        assert answer.status_code == 401
        assert answer.get_json()["error"]["code"] == "unauthorized"

    def test_a_request_with_a_token_that_is_a_prefix_is_refused(self, client: Client) -> None:
        # a token that starts with the right one must not pass
        answer = client.get("/api/v1/listings", headers={"Authorization": f"Bearer {TOKEN[:5]}"})
        assert answer.status_code == 401

    def test_a_request_with_the_token_is_accepted(
        self, client: Client, auth: Dict[str, str]
    ) -> None:
        answer = client.get("/api/v1/listings", headers=auth)
        assert answer.status_code == 200

    def test_a_request_with_another_scheme_is_refused(self, client: Client) -> None:
        answer = client.get("/api/v1/listings", headers={"Authorization": f"Basic {TOKEN}"})
        assert answer.status_code == 401

    def test_the_token_may_come_from_the_environment(
        self, db_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from aimm_core.api.app import create_app

        monkeypatch.setenv("AIMM_ENGINE_TOKEN", TOKEN)
        app = create_app(db_path=str(db_path), token_path=None)
        client = Client(app)
        assert client.get("/api/v1/listings").status_code == 401
        answer = client.get("/api/v1/listings", headers={"Authorization": f"Bearer {TOKEN}"})
        assert answer.status_code == 200

    def test_a_token_file_that_is_readable_by_others_is_refused(
        self, db_path: Path, tmp_path: Path
    ) -> None:
        from aimm_core.api.app import create_app

        loose = tmp_path / "loose-token"
        loose.write_text(TOKEN, encoding="utf-8")
        loose.chmod(0o644)
        app = create_app(db_path=str(db_path), token_path=str(loose))
        answer = Client(app).get("/api/v1/listings", headers={"Authorization": f"Bearer {TOKEN}"})
        assert answer.status_code == 401
        assert "permission" in answer.get_json()["error"]["message"].lower()

    def test_a_missing_token_file_is_refused(self, db_path: Path, tmp_path: Path) -> None:
        from aimm_core.api.app import create_app

        app = create_app(db_path=str(db_path), token_path=str(tmp_path / "nothing-here"))
        answer = Client(app).get("/api/v1/listings", headers={"Authorization": f"Bearer {TOKEN}"})
        assert answer.status_code == 401

    def test_a_write_is_refused_without_the_token_too(
        self, client: Client, listing: Dict[str, Any]
    ) -> None:
        answer = client.post("/api/v1/listings/peoples:LOT-4471/thumbs", json_body={})
        assert answer.status_code == 401


# --- health and version -----------------------------------------------------------------------


class TestHealthAndVersion:
    def test_health_says_the_database_is_there(self, client: Client) -> None:
        answer = client.get("/api/v1/health")
        body = answer.get_json()
        assert body["ok"] is True
        assert body["database"] == "found"

    def test_version_names_the_api_and_the_schema(
        self, client: Client, auth: Dict[str, str]
    ) -> None:
        answer = client.get("/api/v1/version", headers=auth)
        body = answer.get_json()
        assert body["api_version"] == "v1"
        assert body["engine_version"]
        assert body["schema_version"] >= 1

    def test_version_carries_the_hunts(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        repo.add_hunt("estate-sale", "Estate sale")
        body = client.get("/api/v1/version", headers=auth).get_json()
        assert [h["id"] for h in body["hunts"]] == ["estate-sale"]


# --- the listings ----------------------------------------------------------------------------


class TestListings:
    def test_the_listings_are_listed_with_a_total(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        body = client.get("/api/v1/listings", headers=auth).get_json()
        assert body["total"] == 1
        assert body["limit"] == 50
        assert body["offset"] == 0
        assert len(body["items"]) == 1

    def test_a_listing_keeps_the_fields_the_viewer_shows(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        item = client.get("/api/v1/listings", headers=auth).get_json()["items"][0]
        # the fields the v2 viewer reads today (see estate-hunter v2/ reader.py)
        for field in (
            "source",
            "id",
            "title",
            "price",
            "price_value",
            "url",
            "image",
            "images",
            "location",
            "description",
            "seller",
            "stage",
            "rating",
            "reason",
            "ai_comment",
            "state",
            "collected_at",
            "last_seen",
            "end_time",
            "ends_in",
            "ended",
            "bid_count",
            "distance_miles",
            "pickup_address",
            "extras",
        ):
            assert field in item, field

    def test_the_price_is_a_string_and_the_price_value_a_number(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        item = client.get("/api/v1/listings", headers=auth).get_json()["items"][0]
        assert item["price"] == "$1,150.00"
        assert item["price_value"] == 1150.0

    def test_the_extras_carry_what_the_source_added(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        item = client.get("/api/v1/listings", headers=auth).get_json()["items"][0]
        assert item["extras"]["bid_count"] == 3
        assert item["bid_count"] == 3

    def test_the_listing_is_found_by_its_source_and_its_id(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        answer = client.get("/api/v1/listings/peoples:LOT-4471", headers=auth)
        assert answer.status_code == 200
        assert answer.get_json()["title"] == "Used MacBook Pro 14 16GB 512GB"

    def test_a_listing_that_is_not_there_is_not_found(
        self, client: Client, auth: Dict[str, str]
    ) -> None:
        answer = client.get("/api/v1/listings/peoples:nope", headers=auth)
        assert answer.status_code == 404
        assert answer.get_json()["error"]["code"] == "not_found"

    def test_the_search_looks_in_the_title_and_the_description(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        body = client.get("/api/v1/listings?q=macbook", headers=auth).get_json()
        assert body["total"] == 1
        body = client.get("/api/v1/listings?q=spaceship", headers=auth).get_json()
        assert body["total"] == 0

    def test_the_source_filters_the_listings(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any], repo: Repository
    ) -> None:
        repo.upsert_listing(
            source_id="jawa",
            source_listing_id="jawa:xyz",
            url="https://jawa.gg/xyz",
            title="A sofa",
        )
        body = client.get("/api/v1/listings?source=jawa", headers=auth).get_json()
        assert body["total"] == 1
        assert body["items"][0]["source"] == "jawa"

    def test_the_ended_listings_can_be_hidden(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:OLD",
            url="https://peoplesonlineauctions.com/OLD",
            title="An old sofa",
            end_time=time.time() - 60,
        )
        body = client.get("/api/v1/listings", headers=auth).get_json()
        assert body["total"] == 0
        body = client.get("/api/v1/listings?ended=1", headers=auth).get_json()
        assert body["total"] == 1

    def test_the_price_filters_the_listings(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any], repo: Repository
    ) -> None:
        repo.upsert_listing(
            source_id="jawa",
            source_listing_id="jawa:cheap",
            url="https://jawa.gg/cheap",
            title="A cheap thing",
            price=20.0,
        )
        body = client.get("/api/v1/listings?price_max=100", headers=auth).get_json()
        assert [i["title"] for i in body["items"]] == ["A cheap thing"]
        body = client.get("/api/v1/listings?price_min=100", headers=auth).get_json()
        assert [i["title"] for i in body["items"]] == ["Used MacBook Pro 14 16GB 512GB"]

    def test_the_distance_filters_the_listings(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any], repo: Repository
    ) -> None:
        repo.upsert_listing(
            source_id="jawa",
            source_listing_id="jawa:near",
            url="https://jawa.gg/near",
            title="A near thing",
            distance_miles=1.0,
        )
        body = client.get("/api/v1/listings?distance_max=5", headers=auth).get_json()
        assert [i["title"] for i in body["items"]] == ["A near thing"]

    def test_the_hunt_filters_the_listings(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any], repo: Repository
    ) -> None:
        # a second hunt, with a listing of its own
        repo.add_hunt("used-computers", "Used computers", tenant="used-computers")
        repo.upsert_listing(
            source_id="jawa",
            source_listing_id="jawa:other",
            url="https://jawa.gg/other",
            title="Another hunt",
            hunt_id="used-computers",
        )
        body = client.get("/api/v1/listings?hunt_id=estate-sale", headers=auth).get_json()
        assert body["total"] == 1

    def test_the_sort_orders_the_listings(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:a",
            url="https://peoplesonlineauctions.com/a",
            title="A cheap thing",
            price=20.0,
        )
        repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:b",
            url="https://peoplesonlineauctions.com/b",
            title="A dear thing",
            price=900.0,
        )
        body = client.get("/api/v1/listings?sort=price_low", headers=auth).get_json()
        assert [i["price_value"] for i in body["items"]] == [20.0, 900.0]
        body = client.get("/api/v1/listings?sort=price_high", headers=auth).get_json()
        assert [i["price_value"] for i in body["items"]] == [900.0, 20.0]

    def test_a_listing_carries_its_verdict_and_its_duplicates(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any], repo: Repository
    ) -> None:
        repo.add_verdict(
            listing_id=int(listing["id"]),
            hunt_id="estate-sale",
            verdict="INTEREST",
            confidence=0.9,
            reasoning="A laptop is what we look for.",
        )
        body = client.get("/api/v1/listings/peoples:LOT-4471", headers=auth).get_json()
        assert body["verdict"]["verdict"] == "INTEREST"
        assert body["duplicates"] == []


class TestPagination:
    @pytest.fixture(autouse=True)
    def _many(self, repo: Repository) -> None:
        for index in range(10):
            repo.upsert_listing(
                source_id="peoples",
                source_listing_id=f"peoples:{index}",
                url=f"https://peoplesonlineauctions.com/{index}",
                title=f"Thing {index}",
            )

    def test_the_page_is_bounded_by_the_limit(self, client: Client, auth: Dict[str, str]) -> None:
        body = client.get("/api/v1/listings?limit=3", headers=auth).get_json()
        assert len(body["items"]) == 3
        assert body["limit"] == 3
        assert body["total"] == 10

    def test_the_offset_moves_the_window(self, client: Client, auth: Dict[str, str]) -> None:
        first = client.get("/api/v1/listings?limit=5", headers=auth).get_json()["items"]
        second = client.get("/api/v1/listings?limit=5&offset=5", headers=auth).get_json()["items"]
        assert len(second) == 5
        assert {i["id"] for i in first}.isdisjoint({i["id"] for i in second})

    def test_the_limit_is_capped(self, client: Client, auth: Dict[str, str]) -> None:
        body = client.get("/api/v1/listings?limit=100000", headers=auth).get_json()
        assert body["limit"] == 500

    def test_a_negative_offset_is_clamped(self, client: Client, auth: Dict[str, str]) -> None:
        body = client.get("/api/v1/listings?offset=-5", headers=auth).get_json()
        assert body["offset"] == 0

    def test_a_limit_that_is_not_a_number_is_the_default(
        self, client: Client, auth: Dict[str, str]
    ) -> None:
        body = client.get("/api/v1/listings?limit=abc", headers=auth).get_json()
        assert body["limit"] == 50


# --- what the user does with a listing --------------------------------------------------------


class TestUserActions:
    def test_a_thumb_is_recorded(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        answer = client.post(
            "/api/v1/listings/peoples:LOT-4471/thumbs",
            headers=auth,
            json_body={"thumb": "up"},
        )
        assert answer.status_code == 201
        body = answer.get_json()
        assert body["action"] == "interest"

    def test_a_thumb_writes_a_user_action(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any], repo: Repository
    ) -> None:
        client.post(
            "/api/v1/listings/peoples:LOT-4471/thumbs",
            headers=auth,
            json_body={"thumb": "down"},
        )
        actions = repo.list_user_actions()
        assert [a["action"] for a in actions] == ["skip"]
        assert actions[0]["listing_id"] == listing["id"]

    def test_a_thumb_that_is_not_known_is_refused(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        answer = client.post(
            "/api/v1/listings/peoples:LOT-4471/thumbs",
            headers=auth,
            json_body={"thumb": "sideways"},
        )
        assert answer.status_code == 400
        assert answer.get_json()["error"]["code"] == "invalid_request"

    def test_a_watch_is_recorded(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        answer = client.post("/api/v1/listings/peoples:LOT-4471/watch", headers=auth, json_body={})
        assert answer.status_code == 201
        assert answer.get_json()["listing_id"] == listing["id"]

    def test_a_watch_is_in_the_watchlist(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        client.post("/api/v1/listings/peoples:LOT-4471/watch", headers=auth, json_body={})
        body = client.get("/api/v1/watchlist", headers=auth).get_json()
        assert body["total"] == 1
        assert body["items"][0]["listing_id"] == listing["id"]

    def test_the_watchlist_carries_the_listing(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        client.post("/api/v1/listings/peoples:LOT-4471/watch", headers=auth, json_body={})
        body = client.get("/api/v1/watchlist", headers=auth).get_json()
        assert body["items"][0]["listing"]["title"] == "Used MacBook Pro 14 16GB 512GB"

    def test_an_unwatch_removes_it(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        client.post("/api/v1/listings/peoples:LOT-4471/watch", headers=auth, json_body={})
        answer = client.delete("/api/v1/listings/peoples:LOT-4471/watch", headers=auth)
        assert answer.status_code == 204
        body = client.get("/api/v1/watchlist", headers=auth).get_json()
        assert body["total"] == 0

    def test_a_dismiss_is_recorded(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any], repo: Repository
    ) -> None:
        answer = client.post(
            "/api/v1/listings/peoples:LOT-4471/dismiss", headers=auth, json_body={}
        )
        assert answer.status_code == 201
        actions = repo.list_user_actions()
        assert [a["action"] for a in actions] == ["ignore"]

    def test_a_note_is_recorded(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any], repo: Repository
    ) -> None:
        answer = client.post(
            "/api/v1/listings/peoples:LOT-4471/note",
            headers=auth,
            json_body={"note": "call the seller"},
        )
        assert answer.status_code == 201
        actions = repo.list_user_actions()
        assert actions[0]["note"] == "call the seller"

    def test_an_action_on_a_listing_that_is_not_there_is_not_found(
        self, client: Client, auth: Dict[str, str]
    ) -> None:
        answer = client.post("/api/v1/listings/peoples:nope/thumbs", headers=auth, json_body={})
        assert answer.status_code == 404


# --- the hunts and the sources ----------------------------------------------------------------


class TestHunts:
    def test_the_hunts_are_listed(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        repo.add_hunt("estate-sale", "Estate sale", tenant="estate-sale")
        body = client.get("/api/v1/hunts", headers=auth).get_json()
        assert [h["id"] for h in body["hunts"]] == ["estate-sale"]
        assert body["hunts"][0]["name"] == "Estate sale"

    def test_a_hunt_is_created(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        answer = client.post(
            "/api/v1/hunts",
            headers=auth,
            json_body={"id": "used-computers", "name": "Used computers", "max_price": 500},
        )
        assert answer.status_code == 201
        assert answer.get_json()["id"] == "used-computers"
        assert repo.get_hunt("used-computers") is not None

    def test_a_hunt_that_is_already_there_is_a_conflict(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        repo.add_hunt("estate-sale", "Estate sale")
        answer = client.post(
            "/api/v1/hunts", headers=auth, json_body={"id": "estate-sale", "name": "Again"}
        )
        assert answer.status_code == 409
        assert answer.get_json()["error"]["code"] == "conflict"

    def test_a_hunt_without_an_id_is_refused(self, client: Client, auth: Dict[str, str]) -> None:
        answer = client.post("/api/v1/hunts", headers=auth, json_body={"name": "No id"})
        assert answer.status_code == 400

    def test_a_hunt_that_is_not_there_is_not_found(
        self, client: Client, auth: Dict[str, str]
    ) -> None:
        answer = client.get("/api/v1/hunts/nope", headers=auth)
        assert answer.status_code == 404


class TestSources:
    def test_the_sources_are_listed_with_their_health(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        repo.set_source_health("peoples", state="ok", message="fine")
        body = client.get("/api/v1/sources", headers=auth).get_json()
        assert [s["id"] for s in body["sources"]] == ["peoples"]
        assert body["sources"][0]["health"]["state"] == "ok"

    def test_the_health_of_the_sources_is_listed(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        repo.set_source_health("peoples", state="login_required", message="session gone")
        body = client.get("/api/v1/health/sources", headers=auth).get_json()
        assert body["sources"][0]["state"] == "login_required"
        assert body["sources"][0]["message"] == "session gone"

    def test_a_source_that_has_never_run_is_unknown(
        self, client: Client, auth: Dict[str, str]
    ) -> None:
        body = client.get("/api/v1/health/sources", headers=auth).get_json()
        assert body["sources"] == []


# --- the rules -------------------------------------------------------------------------------


class TestRules:
    def test_the_versions_are_listed(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        repo.add_rule_version(hunt_id="estate-sale", content="rules: one", change_summary="first")
        body = client.get("/api/v1/rules", headers=auth).get_json()
        assert body["current"] == 1
        assert body["versions"][0]["change_summary"] == "first"

    def test_one_version_carries_its_content(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        repo.add_rule_version(hunt_id="estate-sale", content="rules: one", change_summary="first")
        body = client.get("/api/v1/rules/1", headers=auth).get_json()
        assert body["content"] == "rules: one"

    def test_a_draft_is_added(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        answer = client.post(
            "/api/v1/rules",
            headers=auth,
            json_body={
                "hunt_id": "estate-sale",
                "content": "rules: two",
                "change_summary": "second",
            },
        )
        assert answer.status_code == 201
        assert answer.get_json()["version"] == 1

    def test_a_pending_change_is_listed(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        repo.add_pending_change(hunt_id="estate-sale", proposed_yaml="rules: three")
        body = client.get("/api/v1/rules/pending", headers=auth).get_json()
        assert body["proposals"][0]["proposed_yaml"] == "rules: three"

    def test_a_pending_change_is_approved(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        change = repo.add_pending_change(hunt_id="estate-sale", proposed_yaml="rules: three")
        answer = client.post(f"/api/v1/rules/pending/{change['id']}/approve", headers=auth)
        assert answer.status_code == 200
        assert answer.get_json()["version"] == 1
        assert repo.get_rule_version(1) is not None

    def test_a_pending_change_is_rejected(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        change = repo.add_pending_change(hunt_id="estate-sale", proposed_yaml="rules: three")
        answer = client.post(f"/api/v1/rules/pending/{change['id']}/reject", headers=auth)
        assert answer.status_code == 200
        assert repo.list_pending_changes(status="pending") == []

    def test_a_change_that_is_not_there_is_not_found(
        self, client: Client, auth: Dict[str, str]
    ) -> None:
        answer = client.post("/api/v1/rules/pending/999/approve", headers=auth)
        assert answer.status_code == 404


# --- the runs and the token usage --------------------------------------------------------------


class TestRuns:
    def test_the_runs_are_listed(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        run = repo.start_run(source_id="peoples", hunt_id="estate-sale")
        repo.finish_run(run["id"], status="ok", listings_seen=5, listings_new=2)
        body = client.get("/api/v1/runs", headers=auth).get_json()
        assert body["total"] == 1
        assert body["runs"][0]["status"] == "ok"
        assert body["runs"][0]["listings_seen"] == 5

    def test_one_run_is_found(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        run = repo.start_run(source_id="peoples", hunt_id="estate-sale")
        answer = client.get(f"/api/v1/runs/{run['id']}", headers=auth)
        assert answer.status_code == 200
        assert answer.get_json()["source_id"] == "peoples"

    def test_the_token_usage_is_counted(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        run = repo.start_run(source_id="peoples", hunt_id="estate-sale")
        repo.finish_run(
            run["id"], status="ok", ai_calls=3, tokens_in=1200, tokens_out=300, cost_usd=0.5
        )
        body = client.get("/api/v1/stats/tokens", headers=auth).get_json()
        assert body["totals"]["calls"] == 3
        assert body["totals"]["tokens_in"] == 1200
        assert body["totals"]["tokens_out"] == 300

    def test_the_listing_stats_are_counted(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        run = repo.start_run(source_id="peoples", hunt_id="estate-sale")
        repo.finish_run(
            run["id"], status="ok", listings_seen=5, listings_new=2, listings_filtered=3
        )
        body = client.get("/api/v1/stats/listings", headers=auth).get_json()
        assert body["totals"] == {"seen": 5, "new": 2, "filtered": 3}
        assert body["by_source"][0]["source_id"] == "peoples"


# --- the event stream --------------------------------------------------------------------------


class TestEvents:
    def test_the_stream_is_open(self, client: Client, auth: Dict[str, str]) -> None:
        answer = client.get("/api/v1/events", headers=auth)
        assert answer.status_code == 200
        assert answer.headers["content-type"].startswith("text/event-stream")

    def test_the_stream_needs_the_token(self, client: Client) -> None:
        answer = client.get("/api/v1/events")
        assert answer.status_code == 401


# --- the routing -------------------------------------------------------------------------------


class TestRouting:
    def test_a_path_that_is_not_there_is_not_found(
        self, client: Client, auth: Dict[str, str]
    ) -> None:
        answer = client.get("/api/v1/nothing", headers=auth)
        assert answer.status_code == 404
        assert answer.get_json()["error"]["code"] == "not_found"

    def test_a_path_outside_the_api_is_not_found(
        self, client: Client, auth: Dict[str, str]
    ) -> None:
        answer = client.get("/listings", headers=auth)
        assert answer.status_code == 404

    def test_the_wrong_method_is_refused(self, client: Client, auth: Dict[str, str]) -> None:
        answer = client.delete("/api/v1/listings", headers=auth)
        assert answer.status_code == 405

    def test_a_body_that_is_not_json_is_refused(
        self, client: Client, auth: Dict[str, str], listing: Dict[str, Any]
    ) -> None:
        from .api_client import Answer  # noqa: F401 - the answer is used below

        answer = client.request(
            "POST",
            "/api/v1/listings/peoples:LOT-4471/note",
            headers={**auth, "content-type": "application/json"},
        )
        assert answer.status_code == 400


# --- the read and write separation ---------------------------------------------------------------


class TestReadOnlyAgainstWrites:
    def test_a_reader_and_a_writer_do_not_break_each_other(
        self, client: Client, auth: Dict[str, str], db_path: Path, repo: Repository
    ) -> None:
        """Two readers reading while a writer writes must not error (WAL)."""
        for index in range(5):
            repo.upsert_listing(
                source_id="peoples",
                source_listing_id=f"peoples:{index}",
                url=f"https://peoplesonlineauctions.com/{index}",
                title=f"Thing {index}",
                price=float(index),
            )

        stop = threading.Event()
        errors: list[str] = []

        def reader() -> None:
            try:
                while not stop.is_set():
                    answer = client.get("/api/v1/listings?limit=50", headers=auth)
                    if answer.status_code != 200:
                        errors.append(f"reader got {answer.status_code}")
                    time.sleep(0.005)
            except Exception as exc:
                errors.append(f"reader raised {exc!r}")

        threads = [threading.Thread(target=reader) for _ in range(2)]
        for thread in threads:
            thread.start()
        try:
            for index in range(5, 40):
                repo.upsert_listing(
                    source_id="peoples",
                    source_listing_id=f"peoples:{index}",
                    url=f"https://peoplesonlineauctions.com/{index}",
                    title=f"Thing {index}",
                    price=float(index),
                )
                time.sleep(0.005)
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=10)
        assert errors == []

    def test_the_writes_go_to_the_database_the_engine_uses(
        self, client: Client, auth: Dict[str, str], db_path: Path, repo: Repository
    ) -> None:
        repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:NEW",
            url="https://peoplesonlineauctions.com/NEW",
            title="A new thing",
        )
        client.post("/api/v1/listings/peoples:NEW/thumbs", headers=auth, json_body={"thumb": "up"})
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM user_actions").fetchall()
        conn.close()
        assert len(rows) == 1

    def test_many_threads_read_at_once_without_an_error(
        self, client: Client, auth: Dict[str, str], repo: Repository
    ) -> None:
        """The API is served by several threads at once; they must not tread on each other."""
        for index in range(20):
            repo.upsert_listing(
                source_id="peoples",
                source_listing_id=f"peoples:{index}",
                url=f"https://peoplesonlineauctions.com/{index}",
                title=f"Thing {index}",
            )

        errors: List[str] = []

        def reader() -> None:
            try:
                for _ in range(20):
                    answer = client.get("/api/v1/listings?limit=50", headers=auth)
                    if answer.status_code != 200:
                        errors.append(f"reader got {answer.status_code}")
            except Exception as exc:
                errors.append(f"reader raised {exc!r}")

        threads = [threading.Thread(target=reader) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert errors == []
