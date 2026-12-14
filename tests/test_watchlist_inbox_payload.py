import asyncio
import threading
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

import api.api_library_router as api_library_router
import server  # noqa: F401
from application_services import persistence
from application_services import automation
from features.watchlist_policy import classify_subscription_episode_states


def test_series_subscriptions_and_recent_receipts_are_scoped_to_the_session(monkeypatch):
    entries = [
        {"base_slug": "legacy", "downloaded_episode_notifications": [{"read": False}]},
        {"base_slug": "mine", "requested_by_user_id": "member", "downloaded_episode_notifications": [{"read": False}]},
        {"base_slug": "other", "requested_by_user_id": "another", "checking": True},
    ]
    hydration_lock = threading.Lock()
    hydration_lock.acquire()
    monkeypatch.setattr(api_library_router, "state", SimpleNamespace(
        watchlist=entries, watchlist_lock=threading.RLock(), watchlist_hydration_lock=hydration_lock,
        jellyfin_cfg={},
    ))
    monkeypatch.setattr(api_library_router, "watchlist_lookup", lambda slug: next(
        (entry for entry in entries if entry["base_slug"] == slug), None,
    ))
    monkeypatch.setattr(api_library_router, "watchlist_payload", lambda: {
        "watchlist": deepcopy(entries), "health": {"checking_count": 1},
    })
    monkeypatch.setattr(api_library_router, "_require_persistent_snapshot", lambda *_: None)
    monkeypatch.setattr(api_library_router, "broadcast", lambda *_: None)
    monkeypatch.setattr("application_services.auth.http_user", lambda request: {
        "id": request.headers.get("x-test-profile"),
    })
    app = FastAPI()
    for path, endpoint in [
        ("/list", api_library_router.api_watchlist_get),
        ("/read", api_library_router.api_watchlist_downloads_read),
        ("/open", api_library_router.api_watchlist_open),
        ("/remove", api_library_router.api_watchlist_remove),
    ]:
        app.add_api_route(path, endpoint, methods=["GET" if path == "/list" else "POST"])

    with TestClient(app) as client:
        assert client.get("/list").status_code == 401
        member = {"x-test-profile": "member"}
        payload = client.get("/list", headers=member).json()
        assert payload["watchlist"] == [entries[1]]
        assert payload["health"]["checking_count"] == 0
        assert client.get("/list", headers={"x-test-profile": "admin-legacy"}).json()["watchlist"] == [entries[0]]
        assert client.post("/read", headers=member, json={"base_slug": "legacy"}).status_code == 404
        assert client.post("/open", headers=member, json={"base_slug": "other"}).status_code == 404
        assert client.post("/remove", headers=member, json={"base_slugs": ["mine", "other"]}).status_code == 404
        response = client.post("/read", headers=member, json={"base_slug": "mine"})
        assert response.json()["watchlist"] == [entries[1]]
        assert entries[1]["downloaded_episode_notifications"][0]["read"]
        assert not entries[0]["downloaded_episode_notifications"][0]["read"]


@pytest.fixture
def inbox_payload(monkeypatch):
    def build(entry, pending=(), queued=()):
        entry = {"base_slug": "series", **entry}
        fake_state = SimpleNamespace(
            watchlist=[entry],
            watchlist_new_slugs={"series": set(pending)},
            picked=set(queued),
            queue_claim_lock=threading.RLock(),
            watchlist_lock=threading.RLock(),
            automation={"auto_download": False},
            jellyfin_cfg={},
            watchlist_global_error="",
        )
        monkeypatch.setattr(persistence, "state", fake_state)
        monkeypatch.setattr(persistence, "_persistence_status", lambda _: {"ok": True})
        return persistence.watchlist_payload.__wrapped__()["watchlist"][0]

    return build


def test_retry_is_planned_instead_of_still_failed(inbox_payload):
    item = inbox_payload(
        {"failed_downloads": {"retry": {"message": "old failure"}}},
        pending={"retry"},
        queued={"retry"},
    )

    assert item["new_count"] == 1
    assert item["queued_count"] == 1
    assert item["open_count"] == item["failed_count"] == 0
    assert item["status"] == "queued"
    assert item["failed_downloads"]["retry"]["message"] == "old failure"


def test_open_includes_unplanned_failures_even_when_check_is_blocked(inbox_payload):
    item = inbox_payload(
        {
            "last_error": "Provider unavailable",
            "failed_downloads": {"failed": {}, "retry": {}, "stale": {}},
            "waiting_release_slugs": ["unreleased"],
        },
        pending={"ready", "failed", "retry", "unreleased"},
        queued={"retry"},
    )

    assert item["new_count"] == 3
    assert item["open_count"] == 2
    assert item["queued_count"] == 1
    assert item["failed_count"] == item["waiting_release_count"] == 1
    assert item["status"] == "blocked"
    assert item["new_count"] == item["open_count"] + item["queued_count"]


def test_queued_attempt_supersedes_stale_waiting_release_marker(inbox_payload):
    item = inbox_payload(
        {"waiting_release_slugs": ["retry", "waiting"]},
        pending={"retry", "waiting"},
        queued={"retry", "not-in-subscription"},
    )

    assert item["new_count"] == item["queued_count"] == 1
    assert item["open_count"] == 0
    assert item["waiting_release_count"] == 1
    assert item["status"] == "queued"


def test_unread_download_label_matches_unread_event_and_keeps_other_states(inbox_payload):
    item = inbox_payload(
        {
            "failed_downloads": {"failed": {}},
            "downloaded_episode_notifications": [
                {"slug": "older", "downloaded_at": 1, "read": False},
                {"slug": "latest", "downloaded_at": 3, "read": True},
                {"slug": "unread", "downloaded_at": 2, "read": False},
            ],
        },
        pending={"failed"},
    )

    assert item["status"] == "failed"
    assert item["open_count"] == item["failed_count"] == 1
    assert item["downloaded_count"] == 2
    assert item["last_unread_downloaded_episode"]["slug"] == "unread"
    assert item["last_downloaded_episode"]["slug"] == "latest"


def test_read_download_history_does_not_create_an_unread_label(inbox_payload):
    item = inbox_payload({
        "downloaded_episode_notifications": [
            {"slug": "read", "downloaded_at": 1, "read": True},
        ],
    })

    assert item["downloaded_count"] == 0
    assert item["last_unread_downloaded_episode"] is None
    assert item["status"] == "current"


def test_language_and_upcoming_episodes_are_waiting_states_not_failures(inbox_payload):
    item = inbox_payload(
        {
            "waiting_language_slugs": ["en-only", "en-only-2"],
            "upcoming_slugs": ["future"],
            "failed_downloads": {"en-only": {"message": "old classification"}},
        },
    )

    assert item["waiting_language_count"] == 2
    assert item["upcoming_count"] == 1
    assert item["failed_count"] == 0
    assert item["status"] == "waiting_for_language"


def test_language_waiting_wins_over_stale_pending_and_failure_state(inbox_payload):
    en_only = {f"fire-country-s04e{episode:02d}" for episode in range(13, 21)}
    en_only.update({"9-1-1-s09e17", "9-1-1-s09e18"})
    item = inbox_payload(
        {
            "waiting_language_slugs": sorted(en_only),
            "failed_downloads": {
                slug: {"message": "old download attempt"} for slug in en_only
            },
        },
        pending=en_only,
    )

    assert item["waiting_language_count"] == 10
    assert item["new_count"] == item["open_count"] == item["failed_count"] == 0
    assert item["status"] == "waiting_for_language"


def test_episode_state_alone_suppresses_stale_language_failure(inbox_payload):
    item = inbox_payload(
        {
            "episode_states": {"9-1-1-s09e17": "waiting_for_language"},
            "failed_downloads": {"9-1-1-s09e17": {"message": "stale"}},
        },
        pending={"9-1-1-s09e17"},
    )

    assert item["waiting_language_count"] == 1
    assert item["open_count"] == item["failed_count"] == 0
    assert item["status"] == "waiting_for_language"


def test_auto_download_rejects_language_and_release_wait_states():
    entry = {
        "waiting_language_slugs": ["fire-country-s04e13"],
        "waiting_release_slugs": ["future-release"],
        "waiting_source_retries": {"future-release": 9999999999},
        "upcoming_slugs": ["future-episode"],
        "episode_states": {"9-1-1-s09e17": "waiting_for_language"},
    }

    for slug in (
        "fire-country-s04e13", "future-release", "future-episode", "9-1-1-s09e17",
    ):
        assert automation._watchlist_episode_is_actionable(entry, slug) is False
    assert automation._watchlist_episode_is_actionable(entry, "ready-de-episode") is True


def test_episode_state_classifier_separates_de_availability_from_en_and_upcoming():
    episodes = [
        SimpleNamespace(slug="de", season=1, episode=1, content_languages=("de",), is_released=True),
        SimpleNamespace(slug="en", season=1, episode=2, content_languages=("en",), is_released=True),
        SimpleNamespace(slug="future", season=1, episode=3, content_languages=("de",), is_released=False),
    ]

    states = classify_subscription_episode_states(
        episodes, "all", enabled_content_languages={"de"}, unreleased_slugs={"future"},
    )

    assert states == {"de": "available", "en": "waiting_for_language", "future": "upcoming"}


@pytest.mark.parametrize(("cutoff", "expected_read"), [
    (2, {"older", "displayed"}),
    (0, set()),
])
def test_acknowledgement_preserves_downloads_outside_displayed_snapshot(
    monkeypatch, cutoff, expected_read,
):
    notifications = [
        {"slug": "older", "downloaded_at": 1, "read": False},
        {"slug": "displayed", "downloaded_at": 2, "read": False},
        {"slug": "arrived-after-render", "downloaded_at": 3, "read": False},
        {"slug": "unknown-time", "read": False},
        {"slug": "invalid-time", "downloaded_at": "unknown", "read": False},
    ]
    entry = {"base_slug": "series", "downloaded_episode_notifications": notifications}
    fake_state = SimpleNamespace(watchlist=[entry], watchlist_lock=threading.RLock())
    snapshots, events = [], []
    monkeypatch.setattr(api_library_router, "state", fake_state)
    monkeypatch.setattr(api_library_router, "watchlist_lookup", lambda _: entry)
    monkeypatch.setattr(
        api_library_router, "watchlist_payload",
        lambda: {"watchlist": deepcopy(fake_state.watchlist)},
    )
    monkeypatch.setattr(
        api_library_router, "_require_persistent_snapshot",
        lambda resource, snapshot: snapshots.append((resource, snapshot)),
    )
    monkeypatch.setattr(api_library_router, "broadcast", events.append)

    response = asyncio.run(api_library_router.api_watchlist_downloads_read(
        api_library_router.WatchlistDownloadsReadBody(
            base_slug="series", downloaded_before=cutoff,
        ),
    ))

    assert {item["slug"] for item in notifications if item["read"]} == expected_read
    assert snapshots == [("watchlist", response["watchlist"])]
    assert events == [{"type": "watchlist_update", **response}]


@pytest.mark.parametrize("cutoff", [-1, float("nan"), float("inf")])
def test_acknowledgement_rejects_invalid_cutoff(cutoff):
    with pytest.raises(ValidationError):
        api_library_router.WatchlistDownloadsReadBody(
            base_slug="series", downloaded_before=cutoff,
        )


@pytest.fixture
def open_subscription(monkeypatch):
    entry = {
        "base_slug": "series",
        "title": "Series",
        "sample_url": "https://provider.example/series",
        "last_error": "Previous check failed",
    }
    series = SimpleNamespace(all_episodes=[SimpleNamespace(slug="new")])
    fake_state = SimpleNamespace(
        watchlist=[entry],
        watchlist_lock=threading.RLock(),
        watchlist_new_slugs={"series": {"old", "new"}},
        series_cache={"series": series},
        jellyfin_cache_lock=threading.RLock(),
        jellyfin_config_generation=1,
        jellyfin_episode_data_generation=1,
        jellyfin_episodes_available=False,
        jellyfin_series_available=False,
        jellyfin_user_episodes_available=False,
    )
    events, saved, withdrawn = [], [], []
    monkeypatch.setattr(api_library_router, "state", fake_state)
    monkeypatch.setattr(api_library_router, "watchlist_lookup", lambda _: entry)
    monkeypatch.setattr(
        api_library_router, "watchlist_payload",
        lambda: {"watchlist": deepcopy(fake_state.watchlist)},
    )
    monkeypatch.setattr(api_library_router, "broadcast", events.append)
    monkeypatch.setattr(api_library_router, "series_to_dict", lambda *_: {"title": "Series"})
    monkeypatch.setattr(
        api_library_router, "get_jellyfin_client",
        lambda: SimpleNamespace(configured=False),
    )
    monkeypatch.setattr(
        api_library_router, "_calculate_watchlist_entry_state",
        lambda *_: {
            "mode": "latest_season", "cleanup_mode": "keep",
            "known_slugs": ["new"], "missing_slugs": {"new"}, "cleanup_items": [],
        },
    )
    monkeypatch.setattr(
        api_library_router, "_persist_watchlist_background",
        lambda: saved.append(deepcopy(entry)),
    )
    monkeypatch.setattr(
        api_library_router, "_cancel_withdrawn_watchlist_slugs",
        lambda slugs, _: withdrawn.append(slugs),
    )
    return fake_state, entry, events, saved, withdrawn


def test_open_publishes_reconciled_subscription_state(open_subscription):
    fake_state, entry, events, saved, withdrawn = open_subscription

    response = asyncio.run(api_library_router.api_watchlist_open(
        api_library_router.WatchlistOpenBody(base_slug="series"),
    ))

    assert response["preselect_slugs"] == ["new"]
    assert fake_state.watchlist_new_slugs["series"] == {"new"}
    assert withdrawn == [{"old"}]
    assert entry["last_error"] == ""
    assert entry["check_in_progress"] is False
    assert saved[-1] == entry
    assert events == [{"type": "watchlist_update", "watchlist": [entry]}]


def test_open_publishes_provider_failure_instead_of_leaving_clients_stale(
    monkeypatch, open_subscription,
):
    fake_state, entry, events, saved, _ = open_subscription
    fake_state.series_cache.clear()
    monkeypatch.setattr(api_library_router, "get_series_for_value", lambda *_: None)

    with pytest.raises(HTTPException) as raised:
        asyncio.run(api_library_router.api_watchlist_open(
            api_library_router.WatchlistOpenBody(base_slug="series"),
        ))

    assert raised.value.status_code == 500
    assert entry["last_error"] == "Serie beim Anbieter nicht abrufbar"
    assert entry["check_in_progress"] is False
    assert saved[-1] == entry
    assert events == [{"type": "watchlist_update", "watchlist": [entry]}]


def test_confirmed_audio_mismatch_waits_without_an_inbox_problem(inbox_payload):
    item = inbox_payload(
        {"failed_downloads": {
            "huhu:75219:show-s10e02": {"audio_language_mismatch": True, "message": "English audio"},
            "broken": {"message": "Connection failed"},
        }},
        pending={"huhu:75219:show-s10e02", "broken"},
    )
    assert item["waiting_language_count"] == 1
    assert item["open_count"] == item["failed_count"] == 1
    assert item["status"] == "failed"

    item = inbox_payload(
        {"failed_downloads": {"episode": {"audio_language_mismatch": True}}},
        pending={"episode"},
    )
    assert item["failed_count"] == item["open_count"] == 0
    assert item["waiting_language_count"] == 1
    assert item["status"] == "waiting_for_language"
