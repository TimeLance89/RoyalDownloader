"""Ownerless pre-household web sessions keep their administrator rights."""
from types import SimpleNamespace

import pytest
import server  # noqa: F401 - register the existing application-service backend

from application_services import auth
from core.auth import SESSION_COOKIE_NAME, SessionStore


class Users:
    def __init__(self, users):
        self._users = {user["id"]: user for user in users}

    def get(self, user_id):
        return self._users.get(user_id)

    def list(self):
        return list(self._users.values())


def _request(token):
    return SimpleNamespace(
        headers={},
        cookies={SESSION_COOKIE_NAME: token},
        url=SimpleNamespace(path="/api/updater/install"),
    )


@pytest.fixture
def store(tmp_path, monkeypatch):
    sessions = SessionStore(tmp_path / "sessions.json")
    users = Users([
        {"id": "admin-legacy", "role": "admin", "enabled": True, "setup_required": False},
        {"id": "kid", "role": "member", "enabled": True, "setup_required": False},
    ])
    auth.configure_auth_dependencies(auth.AuthRuntimeDependencies(
        basic_auth_guard=None, session_store=sessions, user_store=users,
    ))
    monkeypatch.setattr(auth, "backend_value", lambda name: users)
    yield sessions
    auth.configure_auth_dependencies(None)


def test_ownerless_legacy_web_session_resolves_to_legacy_admin(store):
    token = store.create(label="Browser")
    assert auth.http_user(_request(token))["id"] == "admin-legacy"


def test_owned_member_session_is_not_elevated(store):
    token = store.create(label="Browser", user_id="kid")
    assert auth.http_user(_request(token))["role"] == "member"


def test_invalid_token_is_not_elevated(store, monkeypatch):
    monkeypatch.setattr(auth, "_basic_user", lambda *_args: None)
    monkeypatch.setattr(auth, "client_key", lambda _request: "test")
    assert auth.http_user(_request("not-a-token")) is None
