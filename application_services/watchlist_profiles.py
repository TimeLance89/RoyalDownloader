"""Profile boundaries for series subscriptions and their download receipts."""

from fastapi import HTTPException, Request

from features.watchlist_policy import normalize_cleanup_mode, normalize_watch_mode


def watchlist_viewer(request: Request | None, *, required: bool = True) -> str | None:
    if request is None:
        return None  # Trusted in-process callers do not have a profile session.
    from application_services.auth import http_user

    viewer = http_user(request) or {}
    user_id = str(viewer.get("id") or "")
    if not user_id and required:
        raise HTTPException(401, "Profilsitzung erforderlich.")
    return user_id


def owns_watchlist_entry(entry: dict, user_id: str | None) -> bool:
    owner = str(entry.get("requested_by_user_id") or "admin-legacy")
    return user_id is None or owner == user_id


def watchlist_for_viewer(payload: dict, user_id: str | None) -> dict:
    if user_id is None:
        return payload
    items = [entry for entry in payload.get("watchlist", []) if owns_watchlist_entry(entry, user_id)]
    return {
        **payload,
        "watchlist": items,
        "health": {
            **(payload.get("health") or {}),
            "checking_count": sum(bool(entry.get("checking")) for entry in items),
        },
    }


def series_details_for_viewer(payload: dict, user_id: str | None) -> dict:
    if user_id is None:
        return payload
    from application_services import movie_catalog

    with movie_catalog.state.watchlist_lock:
        entry = movie_catalog.watchlist_match_series(
            payload.get("base_slug", ""), payload.get("title", ""),
            tmdb_id=payload.get("tmdb_id"), aliases=payload.get("aliases") or (),
            year=payload.get("year", ""),
        )
        owned = entry is not None and owns_watchlist_entry(entry, user_id)
        return {
            **payload,
            "watchlisted": owned,
            "watch_mode": normalize_watch_mode(entry.get("download_mode") if owned else None),
            "cleanup_mode": normalize_cleanup_mode(entry.get("cleanup_mode") if owned else None),
        }
