"""Authentication policy and request identity services."""

from __future__ import annotations

import base64
import logging
import os
import secrets
from dataclasses import dataclass
from typing import Any

import core.auth as appauth
import core.config as appconfig
from application_services.runtime import backend_value, publish_service
from core.proxy_security import client_ip as secure_client_ip
from core.proxy_security import request_is_secure as trusted_request_is_secure
from core.security_runtime import install_pre_state_security, maybe_upgrade_password_hash

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuthRuntimeDependencies:
    """Mutable runtime objects used by the authentication service.

    Configuration and password policy are normal module imports.  The session
    store and Basic-auth guard are process-owned runtime objects and therefore
    remain explicit injection seams for tests and the composition root.
    """

    basic_auth_guard: Any
    session_store: Any
    user_store: Any = None


_injected_dependencies: AuthRuntimeDependencies | None = None


def configure_auth_dependencies(dependencies: AuthRuntimeDependencies | None) -> None:
    """Install explicit runtime dependencies; ``None`` restores composition fallback."""
    global _injected_dependencies
    _injected_dependencies = dependencies


def _runtime_dependencies() -> AuthRuntimeDependencies:
    dependencies = _injected_dependencies
    if dependencies is not None:
        return dependencies
    # Compatibility fallback for the current composition root.  Unlike the old
    # namespace copy this resolves only the two declared runtime dependencies.
    return AuthRuntimeDependencies(
        basic_auth_guard=backend_value("BASIC_AUTH_GUARD"),
        session_store=backend_value("SESSION_STORE"),
    )


def _session_users():
    return getattr(_runtime_dependencies(), "user_store", None) or backend_value("USER_STORE")


# This service is imported before AppState is constructed.  Security-sensitive
# environment/secret loading and password policy therefore take effect before
# integrations or credentials are read into runtime state.
install_pre_state_security(appconfig, appauth)


# ---------------------------------------------------------------------------
# Anmeldung
#
# Es gibt genau EIN Administratorkonto; die App ist durchgehend auf einen
# Nutzer ausgelegt (eine Watchlist, eine Queue, ein Jellyfin-Benutzer).
# Die Weboberfläche nutzt ein Sitzungs-Cookie. Native Clients können dasselbe
# widerrufbare, serverseitig gehashte Sitzungsformat als Bearer-Token verwenden.
# HTTP-Basic bleibt für bestehende Skripte und Health-Checks zusätzlich gültig.
# ---------------------------------------------------------------------------
def auth_account() -> dict:
    """Aktuell hinterlegtes Konto (settings.ini oder APP_USERNAME/APP_PASSWORD)."""
    store = backend_value("USER_STORE")
    store.ensure_legacy(appconfig.load_auth())
    users = store.list()
    # Compatibility shape for setup/status; the first admin remains visible.
    admin = next((user for user in users if user["role"] == "admin"), None)
    return {"username": admin["username"] if admin else "", "configured": bool(admin), "source": "users"}


def auth_configured() -> bool:
    return bool(auth_account().get("configured"))


def fail_closed_auth_enabled() -> bool:
    """Royal besitzt nach dem Security-Hardening keine offene API-Betriebsart.

    First-run setup is the only unauthenticated administration surface and is
    protected by its one-time bootstrap token. ``APP_REQUIRE_AUTH`` remains a
    compatibility setting but can no longer turn an initialized instance into
    an unauthenticated service when account state is missing or damaged.
    """
    return True


def auth_required() -> bool:
    """All non-public application APIs require an authenticated session."""
    return True


def setup_required() -> bool:
    """Ob die Erst- bzw. Sicherheitsmigration noch abgeschlossen werden muss."""
    return not appconfig.is_initialized() or not auth_configured()


def verify_credentials(username: str, password: str) -> bool:
    """Prüft Zugangsdaten zeitkonstant und aktualisiert alte Hashparameter."""
    user_store = backend_value("USER_STORE")
    user = user_store.find(username)
    if not user:
        # Once the household store contains accounts it is authoritative.
        # Falling back to the legacy admin credentials here would make an old
        # username keep working after a deliberate login-name change.
        existing_users = user_store.list()
        legacy = auth_account()
        if existing_users:
            appauth.verify_password(str(password or ""), legacy.get("password_hash", ""))
            return False
        # Compatibility for installations that have not migrated into the
        # household store yet.
        if not legacy.get("configured"):
            return False
        if not secrets.compare_digest(str(username or "").casefold(), str(legacy.get("username", "")).casefold()):
            appauth.verify_password(str(password or ""), legacy.get("password_hash", ""))
            return False
        user = legacy
    if not user.get("enabled", True) or user.get("setup_required"):
        return False
    if not secrets.compare_digest(str(username or "").casefold(), str(user.get("username", "")).casefold()):
        # Trotzdem eine Hash-Runde rechnen, damit ein falscher Benutzername
        # nicht spürbar schneller beantwortet wird als ein falsches Passwort.
        appauth.verify_password(str(password or ""), user.get("password_hash", ""))
        return False
    if user.get("source") == "env" and not user.get("password_hash"):
        # An environment-only account can still be resolved before first migration.
        legacy_password = str(user.get("env_password") or "")
        return bool(legacy_password and secrets.compare_digest(
            str(password or "").encode("utf-8"), legacy_password.encode("utf-8"),
        ))
    verified = appauth.verify_password(str(password or ""), user.get("password_hash", ""))
    if verified:
        try:
            maybe_upgrade_password_hash(appconfig, appauth, user, str(password or ""))
        except Exception as exc:  # login stays available if a background rehash cannot persist
            logger.warning("Passwort-Hash konnte nicht automatisch aktualisiert werden: %s", exc)
    return verified


def current_user(headers, cookies, *, touch: bool = True) -> dict | None:
    """Authoritative session-bound user context for HTTP boundaries."""
    dependencies = _runtime_dependencies()
    token = authenticated_mobile_token(headers, touch=touch) or authenticated_web_token(cookies, touch=touch)
    user_id = dependencies.session_store.user_id(token)
    user = backend_value("USER_STORE").get(user_id) if user_id else None
    return user if user and user.get("enabled") else None


def current_user_id(headers, cookies, *, touch: bool = True) -> str:
    user = current_user(headers, cookies, touch=touch)
    return str(user.get("id")) if user else ""


def _basic_user(value: str, guard_key: str) -> dict | None:
    if not value or not value.startswith("Basic "):
        return None
    try:
        decoded = base64.b64decode(value[6:], validate=True).decode("utf-8")
        username, password = decoded.split(":", 1)
    except Exception:
        return None
    key = guard_key or "basic-global"
    guard = _runtime_dependencies().basic_auth_guard
    if guard.retry_after(key):
        return None
    user = _session_users().find(username)
    if user and user.get("mfa", {}).get("enabled"):
        # Reject before hashing: Basic has no second-factor exchange.
        return None
    authenticated = verify_credentials(username, password)
    if authenticated:
        guard.register_success(key)
        return user or {"id": "admin-legacy", "role": "admin"}
    guard.register_failure(key)
    return None


def _authorized_basic_header(value: str, guard_key: str = "") -> bool:
    """Erlaubt weiterhin `Authorization: Basic` für Skripte und Monitoring."""
    return _basic_user(value, guard_key) is not None


def http_user(request) -> dict | None:
    """Resolve the actor without extending the legacy Basic policy to v1."""
    user = current_user(request.headers, request.cookies, touch=False)
    if user or request.url.path.startswith("/api/v1/"):
        return user
    legacy = _legacy_session_owner(request.cookies)
    if legacy:
        return legacy
    return _basic_user(request.headers.get("authorization", ""), client_key(request))


def _legacy_session_owner(cookies) -> dict | None:
    """Pre-household web sessions were only ever issued to the single legacy admin.

    They stay valid after the multi-user migration but carry no owner, so the
    administrator check would otherwise reject the very account that created
    them (e.g. the in-app updater answering "Administratorrechte erforderlich").
    """
    token = authenticated_web_token(cookies, touch=False)
    if not token or _runtime_dependencies().session_store.user_id(token, touch=False):
        return None
    user = _session_users().get("admin-legacy")
    if user and user.get("enabled") and user.get("role") == "admin" and not user.get("setup_required"):
        return user
    return None


def _bearer_token(headers) -> str:
    """Liest ein Bearer-Token, ohne es zu protokollieren oder umzuschreiben."""
    value = str(headers.get("authorization", "") or "").strip()
    scheme, separator, credential = value.partition(" ")
    if not separator or scheme.casefold() != "bearer":
        return ""
    token = credential.strip()
    if not token or any(char.isspace() for char in token):
        return ""
    return token


def _session_token(scope_cookies: dict) -> str:
    return str(scope_cookies.get(appauth.SESSION_COOKIE_NAME) or "")


def authenticated_mobile_token(headers, *, touch: bool = True) -> str:
    """Gibt ausschließlich ein gültiges Mobile-Bearer-Token zurück."""
    bearer = _bearer_token(headers)
    if bearer and _runtime_dependencies().session_store.validate(
        bearer, appauth.SESSION_KIND_MOBILE, touch=touch,
    ):
        return bearer if _mfa_session_valid(bearer) else ""
    return ""


def authenticated_web_token(cookies, *, touch: bool = True) -> str:
    """Gibt ausschließlich ein gültiges Browser-Cookie-Token zurück."""
    cookie = _session_token(cookies)
    if cookie and _runtime_dependencies().session_store.validate(
        cookie, appauth.SESSION_KIND_WEB, touch=touch,
    ):
        return cookie if _mfa_session_valid(cookie) else ""
    return ""


def _mfa_session_valid(token) -> bool:
    store = _runtime_dependencies().session_store
    users = _session_users()
    user = users.get(store.user_id(token, touch=False))
    if not user:
        # Pre-household tokens have no owner and therefore cannot prove MFA.
        return not any((users.get(value["id"]) or {}).get("mfa", {}).get("epoch") for value in users.list())
    if not user.get("enabled", True) or user.get("setup_required"):
        return False
    state = user.get("mfa", {})
    if not state.get("enabled") and not state.get("epoch"):
        return True
    # Enrollment invalidates pre-2FA sessions even if revocation fsync fails.
    epoch = state.get("epoch")
    return bool(epoch and secrets.compare_digest(str(epoch), store.auth_epoch(token)))


def request_auth_method(
    headers,
    cookies,
    guard_key: str = "",
    *,
    versioned: bool = False,
    allow_mobile_bearer: bool = True,
    allow_basic: bool = True,
    touch: bool = True,
) -> str:
    """Authentifizierungsweg für Statusantworten; enthält nie Zugangsdaten."""
    if allow_mobile_bearer and authenticated_mobile_token(headers, touch=touch):
        return "bearer"
    if not versioned and authenticated_web_token(cookies, touch=touch):
        return "cookie"
    if (
        not versioned
        and allow_basic
        and _authorized_basic_header(headers.get("authorization", ""), guard_key)
    ):
        return "basic"
    return "none"


def request_is_authenticated(
    headers,
    cookies,
    guard_key: str = "",
    *,
    versioned: bool = False,
    allow_mobile_bearer: bool = True,
    allow_basic: bool = True,
    touch: bool = True,
) -> bool:
    """Gültiges Cookie-/Bearer-Token oder gültiger Basic-Header?"""
    if allow_mobile_bearer and authenticated_mobile_token(headers, touch=touch):
        return True
    if not versioned and authenticated_web_token(cookies, touch=touch):
        return True
    return bool(
        not versioned
        and allow_basic
        and _authorized_basic_header(headers.get("authorization", ""), guard_key)
    )


def trust_cloudflare_headers_enabled() -> bool:
    """Compatibility flag; peer trust is enforced separately by proxy_security."""
    return os.environ.get("TRUST_CLOUDFLARE_HEADERS", "").strip().casefold() in {
        "1", "true", "yes", "on",
    }


def client_key(request) -> str:
    """Spoof-resistant Herkunfts-IP für Sperren und Budgets."""
    return secure_client_ip(request)


def _request_is_secure(request) -> bool:
    """HTTPS only follows forwarding metadata from an explicitly trusted proxy."""
    return trusted_request_is_secure(request)


def _set_session_cookie(response, request, token: str) -> None:
    response.set_cookie(
        appauth.SESSION_COOKIE_NAME,
        token,
        max_age=appauth.DEFAULT_SESSION_TTL_SECONDS,
        httponly=True,
        samesite="strict",
        secure=_request_is_secure(request),
        path="/",
    )


_SERVICE_EXPORTS = (
    "auth_account",
    "auth_configured",
    "fail_closed_auth_enabled",
    "auth_required",
    "setup_required",
    "verify_credentials",
    "current_user",
    "current_user_id",
    "_authorized_basic_header",
    "_bearer_token",
    "_session_token",
    "authenticated_mobile_token",
    "authenticated_web_token",
    "request_auth_method",
    "request_is_authenticated",
    "trust_cloudflare_headers_enabled",
    "client_key",
    "_request_is_secure",
    "_set_session_cookie",
)
publish_service(globals(), _SERVICE_EXPORTS)
