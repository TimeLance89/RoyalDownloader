from threading import Lock
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket

from api.api_websocket_router import WebSocketDependencies, create_websocket_router, websocket_origin_allowed
from application_services.watchlist_profiles import watchlist_for_viewer
from core.websocket_manager import WSManager


async def _receive():
    return {"type": "websocket.disconnect"}


async def _send(_message):
    return None


def websocket(*, origin: str, host="royal.example", forwarded="https"):
    headers = [(b"host", host.encode()), (b"origin", origin.encode())]
    if forwarded:
        headers.append((b"x-forwarded-proto", forwarded.encode()))
    return WebSocket(
        {
            "type": "websocket",
            "path": "/ws",
            "scheme": "ws",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 1234),
            "server": (host, 443),
            "subprotocols": [],
        },
        _receive,
        _send,
    )


def test_websocket_origin_uses_effective_proxy_scheme_and_allowlisted_host(monkeypatch):
    monkeypatch.setenv("ROYAL_ALLOWED_HOSTS", "royal.example")
    assert websocket_origin_allowed(websocket(origin="https://royal.example"))
    assert not websocket_origin_allowed(websocket(origin="http://royal.example"))
    assert not websocket_origin_allowed(websocket(origin="https://other.example"))


def test_public_websocket_host_fails_closed_without_allowlist(monkeypatch):
    monkeypatch.delenv("ROYAL_ALLOWED_HOSTS", raising=False)
    assert not websocket_origin_allowed(websocket(origin="https://royal.example"))


def test_cookie_websocket_without_origin_is_rejected(monkeypatch):
    monkeypatch.setenv("ROYAL_ALLOWED_HOSTS", "royal.example")
    assert not websocket_origin_allowed(websocket(origin=""))


def test_series_subscription_snapshot_and_live_updates_use_socket_profile(monkeypatch):
    monkeypatch.setenv("ROYAL_ALLOWED_HOSTS", "testserver")
    manager = WSManager()
    entries = [
        {"base_slug": "private", "requested_by_user_id": "member", "downloaded_count": 1},
        {"base_slug": "legacy", "downloaded_count": 2},
    ]
    app = FastAPI()
    router, _, _ = create_websocket_router(WebSocketDependencies(
        api_version=1, event_schema_version=1, auth_recheck_seconds=30,
        state=SimpleNamespace(download_state_lock=Lock(), done_jobs=0, total_jobs=0, done_slugs=set(),
                              dl_queue=SimpleNamespace(active_count=lambda: 0, pending_count=lambda: 0)),
        manager=manager, build_queue_payload=lambda: {}, watchlist_payload=lambda: {"watchlist": entries},
        auth_required=lambda: True, authenticated_mobile_token=lambda *_args, **_kwargs: "test-token",
        authenticated_web_token=lambda *_args, **_kwargs: "",
        subscription_event=lambda socket, payload: watchlist_for_viewer(payload, socket.headers["x-test-profile"]),
    ))
    app.include_router(router)

    @app.post("/publish")
    async def publish():
        manager.publish({"type": "jellyfin_update", "watchlist": entries})

    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/ws", headers={"x-test-profile": "member"}) as member:
            assert member.receive_json()["watchlist"] == entries[:1]
            with client.websocket_connect("/api/v1/ws", headers={"x-test-profile": "admin-legacy"}) as admin:
                assert admin.receive_json()["watchlist"] == entries[1:]
                client.post("/publish")
                assert member.receive_json()["watchlist"] == entries[:1]
                assert admin.receive_json()["watchlist"] == entries[1:]
