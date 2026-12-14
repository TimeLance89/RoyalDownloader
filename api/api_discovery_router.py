"""Movie, series, anime, metadata, and discovery HTTP routes."""

# Provider adapters intentionally fail independently at this HTTP boundary.
# ruff: noqa: BLE001

from __future__ import annotations

import asyncio
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, wait
from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from api.interactive_work import run_browse_work as run_in_threadpool
from application_services.series_detail_work import SeriesDetailWork, SeriesDetailsBusy
from application_services.watchlist_profiles import owns_watchlist_entry, series_details_for_viewer, watchlist_viewer

from starlette.responses import JSONResponse

import core.config as appconfig

from api.api_christmas_router import create_christmas_router
from api.api_people_router import create_people_router
from features.monster_series_extension import (
    inject_monster_search_results,
    monster_tmdb_series,
)
from features.movie_releases import release_service, safe_image
from features.home_discovery import HomeDiscoveryService
from features.subscription_languages import subscription_content_languages
from features.movie_probes import MovieProbeIncomplete, movie_detail_probes, movie_probe_context, movie_probe_scope
from providers.aniworld import aniworld_episode_page
from providers.catalog import (
    normalize_content_language,
    provider_content_language,
    provider_content_languages,
    provider_supports_languages,
    provider_track_language,
)
from providers.einschalten import EinschaltenScraper
from providers.filmfrei24 import FilmFrei24Scraper
from providers.filmo import FilmoScraper
from providers.kinoger import KinogerScraper
from providers.kinox import KinoxScraper
from providers.megakino import MegaKinoScraper
from providers.mkissa import anime_episode_page
from providers.models import (
    FilmpalastSeries,
    FilmpalastSeriesResult,
    SeriesEpisode,
    parse_episode_slug,
)
from providers.moflix import MoflixScraper
from providers.ridomovies import RidomoviesScraper
from providers.sflix import SflixScraper
from providers.xcine import XcineScraper

_SERIES_DETAIL_WORK = SeriesDetailWork()
_LIBRARY_WORK = SeriesDetailWork(workers=4, capacity=12, retain_seconds=0, thread_name="interactive-library")
SERIES_DETAIL_WAIT_SECONDS = 2.0


async def _bounded_series_detail_work(identity, work, *, progressive=False):
    key = (identity, getattr(state, "series_path", ""),
           getattr(state, "jellyfin_config_generation", 0), id((await run_in_threadpool(get_tmdb_client))))
    try:
        future = _SERIES_DETAIL_WORK.submit(key, work)
    except SeriesDetailsBusy as exc:
        raise HTTPException(503, {"code": "series_details_busy", "message": str(exc)},
                            headers={"Retry-After": "1"}) from exc
    # asyncio.wait leaves shared work running if this short HTTP wait ends or
    # is cancelled. A provider's own TimeoutError must remain a real failure.
    waiting = asyncio.wrap_future(future)
    waiting.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    done, _ = await asyncio.wait({waiting}, timeout=SERIES_DETAIL_WAIT_SECONDS if progressive else None)
    if waiting not in done:
        raise HTTPException(503, {"code": "series_details_pending", "message": "Serienbestand wird geprüft"},
                            headers={"Retry-After": "1"})
    return waiting.result()


async def _bounded_library_work(identity, work):
    key = (identity, getattr(state, "jellyfin_config_generation", 0))
    try:
        future = _LIBRARY_WORK.submit(key, work)
    except SeriesDetailsBusy as exc:
        raise HTTPException(503, {"code": "jellyfin_checks_busy", "message": "Jellyfin-Abgleiche sind ausgelastet"},
                            headers={"Retry-After": "1"}) from exc
    waiting = asyncio.wrap_future(future)
    waiting.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    return await asyncio.shield(waiting)


router = APIRouter(tags=["discovery"])
_HOME_DISCOVERY = HomeDiscoveryService()
MOVIE_AVAILABILITY_WAIT_SECONDS = 0.8


def aniworld_unavailable_reason():
    if "aniworld" not in state.provider_enabled.get("anime", []):
        return "AniWorld ist in den Quellen deaktiviert."
    if not provider_supports_languages("aniworld", state.content_languages):
        return "AniWorld bietet keine der aktuell aktivierten Inhaltssprachen."
    if not state.provider_health.routing_allowed("aniworld"):
        return "AniWorld ist momentan nicht erreichbar. Royal versucht die Quelle automatisch erneut."
    return ""

TMDB_METADATA_BATCH_BUDGET_SECONDS = 3.0
JELLYFIN_BADGE_WAIT_SECONDS = 12.0
_TMDB_METADATA_POOL = ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="tmdb-metadata",
)
_TMDB_METADATA_BACKGROUND_POOL = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="tmdb-metadata-background",
)
_TMDB_SERIES_METADATA_POOL = ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="tmdb-series-metadata",
)
TMDB_METADATA_PENDING_LIMIT = 128
_TMDB_METADATA_INFLIGHT: dict[tuple, Any] = {}
_TMDB_METADATA_INFLIGHT_LOCK = threading.Lock()


def _discard_tmdb_metadata_future(key: tuple, future) -> None:
    with _TMDB_METADATA_INFLIGHT_LOCK:
        if _TMDB_METADATA_INFLIGHT.get(key) is future:
            _TMDB_METADATA_INFLIGHT.pop(key, None)

# Replaced by ``create_discovery_router`` before the app starts serving. The
# explicit sentinel also gives accidental standalone use a useful failure.
def _unbound_dependency(*_args, **_kwargs):
    raise RuntimeError("Discovery router dependencies are not configured")


state: Any = None
MOVIE_MAX_GLOBAL_PAGE = 0
SERIES_MAX_GLOBAL_PAGE = 0
TMDB_MOVIE_BATCH_MAX_WORKERS = 0
PROVIDER_LABELS: dict = {}
MovieCatalogColdLoadLimit = RuntimeError
SeriesCatalogColdLoadLimit = RuntimeError
_SeriesCatalogEntry = _unbound_dependency
_existing_valid_episode_path = _unbound_dependency
_norm_title = _unbound_dependency
_resolved_movie_year = _unbound_dependency
_series_catalog_sources = _unbound_dependency
_series_entry_to_dict = _unbound_dependency
_series_jellyfin_status = _unbound_dependency
_tmdb_search_results = _unbound_dependency
canonical_movie_genre = _unbound_dependency
clean_genre = _unbound_dependency
clean_movie_title = _unbound_dependency
get_fp_scraper = _unbound_dependency
get_huhu_scraper = _unbound_dependency
get_jellyfin_client = _unbound_dependency
get_jellyfin_library = _unbound_dependency
get_jellyfin_movie_identities = _unbound_dependency
get_jellyfin_series = _unbound_dependency
wait_for_jellyfin_live_ready = _unbound_dependency
get_mkissa_scraper = _unbound_dependency
get_aniworld_scraper = _unbound_dependency
get_series_calendar_service = _unbound_dependency
get_sto_scraper = _unbound_dependency
get_series_for_value = _unbound_dependency
get_tmdb_client = _unbound_dependency
load_movie_for_slug = _unbound_dependency
log = _unbound_dependency
merge_series_snapshots = _unbound_dependency
movie_catalog_page = _unbound_dependency
movie_detail_to_dict = _unbound_dependency
provider_for_value = _unbound_dependency
provider_priority = _unbound_dependency
series_catalog_page = _unbound_dependency
series_payload_missing_seasons = _unbound_dependency
search_series_candidates = _unbound_dependency
series_search_catalog = _unbound_dependency
series_to_dict = _unbound_dependency
strip_source_suffix = _unbound_dependency

_DYNAMIC_CALLS = (
    "_existing_valid_episode_path",
    "_norm_title",
    "_resolved_movie_year",
    "_series_catalog_sources",
    "_series_entry_to_dict",
    "_series_jellyfin_status",
    "_tmdb_search_results",
    "canonical_movie_genre",
    "clean_genre",
    "clean_movie_title",
    "get_fp_scraper",
    "get_huhu_scraper",
    "get_jellyfin_client",
    "get_jellyfin_library",
    "get_jellyfin_movie_identities",
    "get_jellyfin_series",
    "wait_for_jellyfin_live_ready",
    "get_mkissa_scraper",
    "get_aniworld_scraper",
    "get_series_calendar_service",
    "get_sto_scraper",
    "get_series_for_value",
    "get_tmdb_client",
    "load_movie_for_slug",
    "log",
    "merge_series_snapshots",
    "movie_catalog_page",
    "movie_detail_to_dict",
    "provider_for_value",
    "provider_priority",
    "series_catalog_page",
    "series_payload_missing_seasons",
    "search_series_candidates",
    "series_search_catalog",
    "series_to_dict",
    "strip_source_suffix",
)


router.routes.extend(create_people_router(lambda: get_tmdb_client(), enrich_series=_bounded_series_detail_work).routes)


def create_discovery_router(backend) -> APIRouter:
    """Bind the migration facade and return the domain router.

    Callable lookups remain dynamic so tests and runtime adapters can replace a
    provider function on the composition root without rebuilding the app.
    """

    def dynamic(name):
        return lambda *args, **kwargs: getattr(backend, name)(*args, **kwargs)

    globals().update({name: dynamic(name) for name in _DYNAMIC_CALLS})
    globals().update({
        "state": backend.state,
        "MOVIE_MAX_GLOBAL_PAGE": backend.MOVIE_MAX_GLOBAL_PAGE,
        "SERIES_MAX_GLOBAL_PAGE": backend.SERIES_MAX_GLOBAL_PAGE,
        "TMDB_MOVIE_BATCH_MAX_WORKERS": backend.TMDB_MOVIE_BATCH_MAX_WORKERS,
        "PROVIDER_LABELS": backend.PROVIDER_LABELS,
        "MovieCatalogColdLoadLimit": backend.MovieCatalogColdLoadLimit,
        "SeriesCatalogColdLoadLimit": backend.SeriesCatalogColdLoadLimit,
        "_SeriesCatalogEntry": backend._SeriesCatalogEntry,
    })
    discovery = APIRouter(tags=["discovery"])
    discovery.routes.extend(router.routes)
    discovery.routes.extend(create_christmas_router(backend).routes)
    return discovery


# ── Start-page composition ────────────────────────────────────────────────
class HomeLayoutBody(BaseModel):
    hero_visible: bool = True
    rail_order: list[str] = Field(default_factory=list, max_length=13)
    hidden_rails: list[str] = Field(default_factory=list, max_length=13)


@router.get("/api/v1/home/layout")
@router.get("/api/home/layout")
async def api_home_layout_get():
    def _work():
        return state.home_layout.public_layout()

    return await run_in_threadpool(_work)


@router.put("/api/v1/home/layout")
@router.put("/api/home/layout")
async def api_home_layout_put(body: HomeLayoutBody):
    try:
        return await run_in_threadpool(state.home_layout.update, body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


# ── Royal Discovery 3.0 (isolated Home recommendations) ──────────────────
@router.get("/api/v1/home/discovery")
@router.get("/api/home/discovery")
async def api_home_discovery(request: Request):
    """Authenticated, user-specific TMDB ideas; never implies download availability."""
    from application_services.auth import current_user

    user = await run_in_threadpool(current_user, request.headers, request.cookies)
    if not user or not user.get("id"):
        raise HTTPException(401, "Anmeldung erforderlich.")
    owner_id = str(user["id"])
    from api.profile_owner_guard import require_profile_owner
    require_profile_owner(request.headers, owner_id)
    # Operations may disable only the new TMDB Home suggestions without
    # changing download, provider, search, or existing Home behavior.
    if os.getenv("ROYAL_HOME_DISCOVERY_V3_ENABLED", "1").strip().lower() in {
        "0", "off", "false", "no",
    }:
        return {"available": False, "results": [], "disabled": True}

    def _work():
        profiles = getattr(state, "taste_profiles", None)
        if profiles is None:
            # Never substitute a shared legacy profile for an authenticated user.
            return {"available": False, "results": []}
        profile_store = profiles.for_user(owner_id)
        profile = profile_store.public_profile()
        client = get_tmdb_client()
        return _HOME_DISCOVERY.get(owner_id, profile, client)

    return await run_in_threadpool(_work)


# ── Genres ──────────────────────────────────────────────────────────────────
@router.get("/api/v1/genres")
@router.get("/api/genres")
async def api_genres():
    def _work():
        loaders = {
            "filmfrei24": lambda: FilmFrei24Scraper(progress_cb=log).list_genres(),
            "filmo": lambda: FilmoScraper(progress_cb=log).list_genres(),
            "filmpalast": lambda: get_fp_scraper().list_genres(),
            "huhu": lambda: get_huhu_scraper().list_genres(),
            "moflix": lambda: MoflixScraper(progress_cb=log).list_genres(),
            "einschalten": lambda: EinschaltenScraper(progress_cb=log).list_genres(),
            "kinox": lambda: KinoxScraper(progress_cb=log).list_genres(),
            "kinoger": lambda: KinogerScraper(progress_cb=log).list_genres(),
            "megakino": lambda: MegaKinoScraper(progress_cb=log).list_genres(),
            "xcine": lambda: XcineScraper(progress_cb=log).list_genres(),
            "sflix": lambda: SflixScraper(progress_cb=log).list_genres(),
            "ridomovies": lambda: RidomoviesScraper(progress_cb=log).list_genres(),
        }
        cleaned = {provider: set() for provider in appconfig.MOVIE_PROVIDER_DEFAULTS}
        for provider in provider_priority("movies"):
            try:
                values = loaders[provider]()
            except Exception as exc:
                log(f"{PROVIDER_LABELS[provider]} Genres übersprungen: {exc}", "warn")
                continue
            cleaned[provider] = {
                clean_genre(genre)
                for genre in values
                if clean_genre(genre)
            }
        return cleaned

    provider_genres = await run_in_threadpool(_work)
    ff_c = provider_genres["filmfrei24"]
    fo_c = provider_genres["filmo"]
    fp_c = provider_genres["filmpalast"]
    hh_c = provider_genres["huhu"]
    mx_c = provider_genres["moflix"]
    es_c = provider_genres["einschalten"]
    kx_c = provider_genres["kinox"]
    kg_c = provider_genres["kinoger"]
    mk_c = provider_genres["megakino"]
    xc_c = provider_genres["xcine"]
    sf_c = provider_genres["sflix"]
    rm_c = provider_genres["ridomovies"]
    state.filmfrei24_provider_genres = ff_c
    state.filmo_provider_genres = fo_c
    state.fp_provider_genres = fp_c
    state.huhu_provider_genres = hh_c
    state.moflix_provider_genres = mx_c
    state.einschalten_provider_genres = es_c
    state.kinox_provider_genres = kx_c
    state.kinoger_provider_genres = kg_c
    state.megakino_provider_genres = mk_c
    state.xcine_provider_genres = xc_c
    state.sflix_provider_genres = sf_c
    state.ridomovies_provider_genres = rm_c
    genres = sorted(
        {
            canonical_movie_genre(genre)
            for genre in (
                ff_c | fo_c | fp_c | hh_c | mx_c | es_c | kx_c | kg_c | mk_c | xc_c | sf_c
                | rm_c
            )
            if canonical_movie_genre(genre).casefold()
            not in {"deutsch", "englisch", "english", "german"}
        },
        key=str.casefold,
    )
    return {"genres": genres}


# ── Filme: Suche / Listen / Genre ───────────────────────────────────────────
@router.get("/api/v1/movie-worlds/catalog")
@router.get("/api/movie-worlds/catalog")
async def api_movie_world_catalog():
    """Curated navigation metadata; no TMDB key required just to browse categories."""
    from integrations.tmdb_movie_worlds import public_movie_world_catalog

    return public_movie_world_catalog()


@router.get("/api/v1/movie-collections")
@router.get("/api/movie-collections")
async def api_movie_collections(query: str = ""):
    """TMDB-Filmreihen suchen; Anbieter werden hier bewusst nicht berührt."""
    q = " ".join(str(query or "").split()).strip()
    if not q:
        return {"results": []}
    client = await run_in_threadpool(get_tmdb_client)
    if not client.configured:
        raise HTTPException(503, "Für Filmreihen muss TMDB konfiguriert sein.")
    results = await run_in_threadpool(client.search_movie_collections, q)
    return {"results": results}


@router.get("/api/v1/movie-collections/{collection_id}")
@router.get("/api/movie-collections/{collection_id}")
async def api_movie_collection(collection_id: int):
    """Reihendetails liefern; die Anbieterprüfung startet erst im Client danach."""
    if collection_id <= 0:
        raise HTTPException(400, "Ungültige TMDB-Kollektions-ID.")
    client = await run_in_threadpool(get_tmdb_client)
    if not client.configured:
        raise HTTPException(503, "Für Filmreihen muss TMDB konfiguriert sein.")
    collection = await run_in_threadpool(client.movie_collection, collection_id)
    if not collection:
        raise HTTPException(404, "Filmreihe wurde bei TMDB nicht gefunden.")
    return {"collection": collection}


@router.get("/api/v1/movies")
@router.get("/api/movies")
async def api_movies(mode: str = "search", query: str = "", genre: str = "", page: int = 1,
                     world: str = "", language: str = "de", period: str = "all",
                     rating: str = "all", sort: str = "default"):
    if page < 1 or page > MOVIE_MAX_GLOBAL_PAGE:
        raise HTTPException(400, f"Seite muss zwischen 1 und {MOVIE_MAX_GLOBAL_PAGE} liegen.")

    def _work():
        if mode == "world":
            client = get_tmdb_client()
            if not client.configured:
                raise HTTPException(503, "TMDB für Filmwelten in den Einstellungen konfigurieren. / Configure TMDB in settings.")
            try:
                return client.movie_world(world, page, language=language, period=period,
                                         rating=rating, sort=sort, genre=genre)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(502, "Filmwelt nicht verfügbar. / Movie world unavailable.") from exc
        if mode == "search":
            q = query.strip()
            if not q:
                return {
                    "results": [], "category": None, "page": 1,
                    "has_more": False, "sources": [],
                }
            if not get_tmdb_client().configured:
                raise HTTPException(
                    503,
                    "Für die eindeutige Filmsuche muss TMDB in den Einstellungen konfiguriert sein.",
                )
            results = _tmdb_search_results(q)
            return {
                "results": results, "category": None, "page": 1,
                "has_more": False, "sources": [],
            }

        category = "genre" if mode == "genre" else mode if mode in {"new", "top"} else "new"
        try:
            catalog = movie_catalog_page(category, page, genre if category == "genre" else "")
        except MovieCatalogColdLoadLimit as exc:
            raise HTTPException(409, str(exc)) from exc
        return {**catalog, "category": category}

    data = await run_in_threadpool(_work)
    result_dicts = [
        dict(result) if isinstance(result, dict) else asdict(result)
        for result in data["results"]
    ]
    for result in result_dicts:
        if result.get("provider"):
            result["title"] = clean_movie_title(result.get("title", ""))
        reason = data.get("discovery_reasons", {}).get(result.get("slug"))
        if reason:
            result["discovery_reason"] = reason
    # Jellyfin ist eine nachgelagerte Badge-Anreicherung. Der separate
    # /jellyfin/matches-Aufruf der Weboberflaeche aktualisiert sie asynchron;
    # eine grosse oder schlafende NAS-Bibliothek blockiert dadurch nicht mehr
    # die Filmkarten und Poster.
    return {
        "results": result_dicts,
        "category": data["category"],
        "page": data["page"],
        "page_complete": data.get("page_complete", True),
        "refresh_pending": data.get("refresh_pending", False),
        "has_more": data["has_more"],
        # Rückwärtskompatibel für ältere Web-Builds. Semantisch ist dies jetzt
        # korrekt: Eine weitere globale Seite ist tatsächlich vorhanden.
        "last_page_full": data["has_more"],
        "sources": data["sources"],
        "total_results": data.get("total_results"),
    }


@router.get("/api/v1/movie/{slug:path}")
@router.get("/api/movie/{slug:path}")
async def api_movie(slug: str, tmdb_id: int | None = None, progressive: bool = False):
    def _work():
        settings = movie_probe_context(state) if progressive else None
        movie = None if progressive else state.fp_movies.get(slug)
        direct_error = None
        if movie is None or not getattr(movie, "hosters", None):
            try:
                movie = load_movie_for_slug(slug)
            except Exception as exc:
                if tmdb_id is None or slug.casefold() == f"tmdb:{tmdb_id}":
                    raise
                log(f"Direkte Filmquelle fehlgeschlagen ({slug}), suche TMDB-Fallback: {exc}", "warn")
                direct_error = exc
                movie = None
        if (
            (movie is None or not getattr(movie, "hosters", None))
            and tmdb_id is not None
            and slug.casefold() != f"tmdb:{tmdb_id}"
        ):
            try:
                movie = load_movie_for_slug(f"tmdb:{tmdb_id}")
                if progressive and settings != movie_probe_context(state):
                    raise MovieProbeIncomplete("Die Quelleneinstellungen haben sich während der Prüfung geändert.")
                if movie is not None and getattr(state, "movie_source_cache", None) is not None:
                    with state.movie_source_cache_lock:
                        sources = state.movie_source_cache.get(f"tmdb:{tmdb_id}")
                        if sources:
                            state.movie_source_cache[slug] = list(sources)
            except (LookupError, ValueError):
                movie = None
        if movie is not None and getattr(movie, "hosters", None):
            if progressive and settings != movie_probe_context(state):
                raise MovieProbeIncomplete("Die Quelleneinstellungen haben sich während der Prüfung geändert.")
            state.fp_movies[slug] = movie
            payload = movie_detail_to_dict(slug, movie)
            if progressive:
                complete = not getattr(movie, "_movie_availability_incomplete", False)
                checked_at = getattr(movie, "_movie_probe_checked_at", time.time())
                payload["availability"] = {"state": "available", "complete": complete,
                    "checked_at": checked_at, "expires_at": checked_at + 180 if complete else time.time() + 1,
                    "retry_after_ms": 1200}
            return payload
        if direct_error is not None:
            raise MovieProbeIncomplete("Die direkte Quelle konnte nicht abschließend geprüft werden.") from direct_error
        return None

    def _probe():
        context = movie_probe_context(state)
        with movie_probe_scope():
            payload = _work()
        if context != movie_probe_context(state):
            raise MovieProbeIncomplete("Die Quelleneinstellungen haben sich während der Prüfung geändert.")
        return payload

    def pending(state_name="checking"):
        return JSONResponse(status_code=202, content={"slug": slug, "hosters": [],
            "availability": {"state": state_name, "complete": False,
                             "retry_after_ms": 5000 if state_name == "retrying" else 1200}},
            headers={"Cache-Control": "no-store", "Retry-After": "2"})

    try:
        if progressive:
            context = (movie_probe_context(state), tuple((await run_in_threadpool(provider_priority, 'movies'))), slug, tmdb_id)
            future = movie_detail_probes.submit(context, slug, _probe)
            if future is None:
                return pending()
            try:
                payload = await run_in_threadpool(future.result, MOVIE_AVAILABILITY_WAIT_SECONDS)
            except FutureTimeout:
                if not future.done():
                    return pending()
                raise
        else:
            payload = await run_in_threadpool(_work)
    except (MovieProbeIncomplete, TimeoutError, ConnectionError) as exc:
        log(f"Filmprüfung noch offen ({slug}): {exc}", "warn")
        if progressive:
            return pending("retrying")
        raise HTTPException(503, {"code": "movie_probe_pending",
                                 "message": "Quellenprüfung noch offen. Bitte erneut versuchen."}) from exc
    except LookupError as exc:
        log(f"Filmquelle nicht verfügbar ({slug}): {exc}", "warn")
        payload = None
    except Exception as exc:
        log(f"Filmprüfung fehlgeschlagen ({slug}): {exc}", "warn")
        raise HTTPException(502, {"code": "movie_provider_unavailable",
                                 "message": "Anbieter derzeit nicht erreichbar."}) from exc
    if payload is None:
        raise HTTPException(
            404,
            {
                "code": "movie_hoster_unavailable",
                "message": "Aktuell ist für diesen Film kein Hoster verfügbar.",
            },
        )
    return payload


class PreloadBody(BaseModel):
    slugs: list[str]


@router.post("/api/v1/movies/preload")
@router.post("/api/movies/preload")
async def api_movies_preload(body: PreloadBody):
    def _work():
        payloads = {}
        for slug in body.slugs:
            movie = state.fp_movies.get(slug)
            if movie is None:
                movie = load_movie_for_slug(slug)
            if movie is not None:
                state.fp_movies[slug] = movie
                payloads[slug] = movie_detail_to_dict(slug, movie)
        return payloads

    payloads = await run_in_threadpool(_work)
    return {"movies": payloads}


class MovieMetadataItem(BaseModel):
    slug: str
    title: str
    year: str = ""
    tmdb_id: int | None = None
    media_type: str = "movie"
    aliases: list[str] = Field(default_factory=list, max_length=12)


class MovieMetadataBody(BaseModel):
    items: list[MovieMetadataItem]
    background: bool = False


class SeriesMetadataItem(BaseModel):
    base_slug: str
    title: str
    year: str = ""
    tmdb_id: int | None = None


class SeriesMetadataBody(BaseModel):
    items: list[SeriesMetadataItem]


@router.post("/api/v1/tmdb/movie")
@router.post("/api/tmdb/movie")
async def api_tmdb_movie(item: MovieMetadataItem):
    """Vollständige TMDB-Details eines Films – ohne Anbieter-/Hoster-Aufruf."""
    client = await run_in_threadpool(get_tmdb_client)
    if not client.configured:
        return {"movie": None}
    title = clean_movie_title(item.title)
    if item.tmdb_id:
        movie = await run_in_threadpool(
            client.movie_by_id, item.tmdb_id, title,
        )
    else:
        movie = await run_in_threadpool(client.movie, title, item.year)
    return {"movie": movie}


@router.post("/api/v1/jellyfin/matches")
@router.post("/api/jellyfin/matches")
async def api_jellyfin_matches(body: MovieMetadataBody):
    """Liefert schnelle Bibliotheks-Badges für Filme, Serien und Anime."""
    def _work():
        client = get_jellyfin_client()
        if not client.configured:
            return {
                "configured": False, "available": True, "matches": {},
                "statuses": {item.slug: "unconfigured" for item in body.items[:100]},
            }
        requested = body.items[:100]
        needs_movies = any(item.media_type == "movie" for item in requested)
        needs_series = any(item.media_type != "movie" for item in requested)
        if needs_movies:
            wait_for_jellyfin_live_ready(timeout=JELLYFIN_BADGE_WAIT_SECONDS)
        movie_items = get_jellyfin_movie_identities() if needs_movies else []
        series_items = get_jellyfin_series() if needs_series else []
        with state.jellyfin_cache_lock:
            movie_available = not needs_movies or bool(
                movie_items is not None and state.jellyfin_movie_identities_available
            )
            series_available = not needs_series or bool(
                series_items is not None and state.jellyfin_series_available
            )
        movie_matches = {}
        movie_requests = [item for item in requested if item.media_type == "movie"]
        match_many = getattr(client, "match_many", None)
        if movie_available and movie_requests and callable(match_many):
            batch_matches = match_many([{
                "title": clean_movie_title(item.title),
                "year": item.year,
                "tmdb_id": item.tmdb_id,
            } for item in movie_requests], items=movie_items)
            movie_matches = dict(zip(
                (item.slug for item in movie_requests), batch_matches, strict=True,
            ))
        statuses = {}
        matches = {}
        for item in requested:
            if item.media_type == "movie":
                if not movie_available:
                    statuses[item.slug] = "unavailable"
                    continue
                owned = movie_matches.get(item.slug) if callable(match_many) else client.match(
                    clean_movie_title(item.title), item.year,
                    items=movie_items, tmdb_id=item.tmdb_id,
                )
            else:
                if not series_available:
                    statuses[item.slug] = "unavailable"
                    continue
                series_ids = client.series_ids_for(
                    item.title, tmdb_id=item.tmdb_id, aliases=item.aliases, items=series_items,
                )
                if series_ids is None:
                    statuses[item.slug] = "ambiguous"
                    continue
                owned = bool(series_ids)
            matches[item.slug] = owned
            statuses[item.slug] = "owned" if owned else "missing"
        return {
            "configured": True,
            "available": movie_available and series_available,
            "matches": matches,
            "statuses": statuses,
        }
    return await _bounded_library_work(("matches", body.model_dump_json()), _work)


@router.post("/api/v1/tmdb/movies")
@router.post("/api/tmdb/movies")
async def api_tmdb_movies(body: MovieMetadataBody):
    """Lädt schnelle TMDB-Listenmetadaten parallel, ohne Hoster-Seiten."""
    if not (await run_in_threadpool(get_tmdb_client)).configured or not body.items:
        return {"movies": {}}

    def _work():
        tmdb_client = get_tmdb_client()
        cached_now_playing = getattr(tmdb_client, "cached_now_playing_ids", None)
        now_playing_ids = cached_now_playing() if callable(cached_now_playing) else set()
        unique = {}
        for item in body.items[:100]:
            title = clean_movie_title(item.title)
            key = (
                ("tmdb", str(item.tmdb_id))
                if item.tmdb_id
                else ("title", _norm_title(title), str(item.year or ""))
            )
            group = unique.setdefault(key, {
                "title": title,
                "year": item.year,
                "tmdb_id": item.tmdb_id,
                "slugs": [],
            })
            group["slugs"].append(item.slug)

        def _group_metadata(group: dict) -> dict[str, dict]:
            if group["tmdb_id"]:
                metadata = tmdb_client.movie_summary_by_id(
                    group["tmdb_id"], group["title"],
                ) or tmdb_client.movie_summary(group["title"], group["year"])
                return {slug: metadata for slug in group["slugs"] if metadata}
            if group["year"]:
                metadata = tmdb_client.movie_summary(group["title"], group["year"])
                return {slug: metadata for slug in group["slugs"] if metadata}

            wanted = _norm_title(group["title"])
            exact = [
                candidate for candidate in tmdb_client.search_movies(group["title"], max_results=20)
                if wanted in {
                    _norm_title(candidate.get("title", "")),
                    _norm_title(candidate.get("original_title", "")),
                }
            ]
            by_id = {str(candidate.get("tmdb_id") or ""): candidate for candidate in exact}
            by_id.pop("", None)
            if len(by_id) == 1:
                metadata = next(iter(by_id.values()))
                return {slug: metadata for slug in group["slugs"]}
            if len(by_id) < 2:
                metadata = tmdb_client.movie_summary(group["title"], "")
                return {slug: metadata for slug in group["slugs"] if metadata}

            # Gleicher Titel, verschiedene Filme: Die Katalogseite des
            # Anbieters ist jetzt die einzige zulässige Quelle für das Jahr.
            resolved = {}
            for slug in group["slugs"]:
                try:
                    movie = state.fp_movies.get(slug) or load_movie_for_slug(slug)
                except Exception as exc:
                    log(f"TMDB-Jahresauflösung fehlgeschlagen ({slug}): {exc}", "warn")
                    continue
                year = _resolved_movie_year(
                    getattr(movie, "title", ""), getattr(movie, "year", ""),
                ) if movie else ""
                matches = [candidate for candidate in by_id.values() if str(candidate.get("year") or "") == year]
                if year and len(matches) == 1:
                    state.fp_movies[slug] = movie
                    resolved[slug] = matches[0]
            return resolved

        result = {}
        groups = list(unique.values())
        pool = _TMDB_METADATA_BACKGROUND_POOL if body.background else _TMDB_METADATA_POOL
        futures = []
        for group in groups:
            job_key = (
                "background" if body.background else "interactive",
                str(group.get("tmdb_id") or ""),
                "" if group.get("tmdb_id") else _norm_title(group["title"]),
                str(group.get("year") or ""),
                tuple(group["slugs"]),
            )
            created = False
            with _TMDB_METADATA_INFLIGHT_LOCK:
                future = _TMDB_METADATA_INFLIGHT.get(job_key)
                if future is None:
                    if len(_TMDB_METADATA_INFLIGHT) >= TMDB_METADATA_PENDING_LIMIT:
                        futures.append((group, None))
                        continue
                    future = pool.submit(_group_metadata, group)
                    _TMDB_METADATA_INFLIGHT[job_key] = future
                    created = True
            if created:
                future.add_done_callback(
                    lambda done, key=job_key: _discard_tmdb_metadata_future(key, done)
                )
            futures.append((group, future))

        done, _pending = wait(
            {future for _group, future in futures if future is not None},
            timeout=TMDB_METADATA_BATCH_BUDGET_SECONDS,
        )
        for group, future in futures:
            if future not in done:
                continue
            try:
                resolved = future.result()
            except Exception as exc:
                log(f"TMDB-Vorladen fehlgeschlagen ({group['title']}): {exc}", "warn")
                resolved = {}
            for slug, metadata in resolved.items():
                metadata = {
                    **metadata,
                    "in_cinema": metadata.get("tmdb_id") in now_playing_ids,
                    "catalog_identity_version": 2,
                }
                result[slug] = metadata
        return result

    return {"movies": await run_in_threadpool(_work)}


@router.get("/api/tmdb/now-playing")
async def api_tmdb_now_playing():
    """Lädt Kinostatus getrennt von den zeitkritischen Poster-Anfragen."""
    client = await run_in_threadpool(get_tmdb_client)
    if not client.configured:
        return {"ids": [], "movies": [], "available": False}
    try:
        ids = await run_in_threadpool(client.now_playing_ids)
    except Exception as exc:
        log(f"TMDB-Kinostatus konnte nicht geladen werden: {exc}", "warn")
        return {"ids": [], "movies": [], "available": False}
    movies = await run_in_threadpool(client.cached_now_playing_movies)
    return {"ids": sorted(ids), "movies": movies, "available": True}


@router.post("/api/v1/tmdb/series")
@router.post("/api/tmdb/series")
async def api_tmdb_series(body: SeriesMetadataBody):
    """Lädt Serien-Backdrops innerhalb eines festen First-Paint-Budgets."""
    if not (await run_in_threadpool(get_tmdb_client)).configured or not body.items:
        return {"series": {}, "pending": []}

    def _work():
        unique = {}
        for item in body.items[:100]:
            title = strip_source_suffix(item.title)
            key = (title.casefold(), str(item.year or ""), item.tmdb_id)
            group = unique.setdefault(
                key,
                {"title": title, "year": item.year, "tmdb_id": item.tmdb_id, "base_slugs": []},
            )
            group["base_slugs"].append(item.base_slug)

        result = {}
        groups = list(unique.values())
        client = get_tmdb_client()
        futures = []
        for group in groups:
            job_key = (
                "series",
                group["title"].casefold(),
                str(group.get("year") or ""),
                group["tmdb_id"],
            )
            created = False
            with _TMDB_METADATA_INFLIGHT_LOCK:
                future = _TMDB_METADATA_INFLIGHT.get(job_key)
                if future is None:
                    if len(_TMDB_METADATA_INFLIGHT) >= TMDB_METADATA_PENDING_LIMIT:
                        futures.append((group, None))
                        continue
                    future = (_TMDB_SERIES_METADATA_POOL.submit(
                        client.series_by_id, group["tmdb_id"], group["title"],
                    ) if group["tmdb_id"] else _TMDB_SERIES_METADATA_POOL.submit(
                        client.series_summary, group["title"], group["year"],
                    ))
                    _TMDB_METADATA_INFLIGHT[job_key] = future
                    created = True
            if created:
                future.add_done_callback(
                    lambda done, key=job_key: _discard_tmdb_metadata_future(key, done)
                )
            futures.append((group, future))

        done, _pending = wait(
            {future for _group, future in futures if future is not None},
            timeout=TMDB_METADATA_BATCH_BUDGET_SECONDS,
        )
        pending_base_slugs = []
        for group, future in futures:
            if future not in done:
                pending_base_slugs.extend(group["base_slugs"])
                continue
            try:
                metadata = future.result()
            except Exception as exc:
                log(f"TMDB-Serienbild fehlgeschlagen ({group['title']}): {exc}", "warn")
                metadata = None
            if metadata:
                for base_slug in group["base_slugs"]:
                    result[base_slug] = metadata
        return {"series": result, "pending": pending_base_slugs}

    return await run_in_threadpool(_work)


# ── Serien ───────────────────────────────────────────────────────────────────
@router.get("/api/v1/series")
@router.get("/api/series")
async def api_series(mode: str = "search", query: str = "", letter: str = "", page: int = 1,
                     received: Annotated[int | None, Query(ge=0, le=32)] = None, request: Request = None):
    if page < 1 or page > SERIES_MAX_GLOBAL_PAGE:
        raise HTTPException(400, f"Seite muss zwischen 1 und {SERIES_MAX_GLOBAL_PAGE} liegen.")

    def _work():
        if mode == "search":
            q = query.strip()
            if not q:
                return {
                    "entries": [], "direct_series": None, "mode": "search",
                    "page": 1, "has_more": False, "sources": [],
                }
            if q.startswith("http"):
                series = get_series_for_value(q)
                if series is None:
                    return {
                        "entries": [], "direct_series": None, "mode": "search",
                        "page": 1, "has_more": False, "sources": [],
                    }
                stub = FilmpalastSeriesResult(
                    title=series.title, base_slug=series.base_slug,
                    sample_slug=series.all_episodes[0].slug if series.all_episodes else "",
                    sample_url=series.url,
                    year=series.year,
                    cover_url=series.cover_url,
                )
                state.series_cache[series.base_slug] = series
                provider = provider_for_value(stub.sample_slug or stub.base_slug or stub.sample_url)
                entry = _SeriesCatalogEntry(provider, stub, (provider,))
                return {
                    "entries": [entry],
                    "direct_series": series_to_dict(series, defer_checks=True),
                    "mode": "search", "page": 1, "has_more": False,
                    "sources": _series_catalog_sources(
                        [entry], provider_priority("series"),
                    ),
                }
            try:
                catalog = series_search_catalog(q)
            except Exception as exc:
                log(f"Serien-Suche fehlgeschlagen: {exc}", "warn")
                catalog = {
                    "entries": [], "page": 1, "has_more": False, "sources": [],
                }
            return {**catalog, "direct_series": None, "mode": "search"}

        browse_mode = mode if mode in {"discover", "new", "trending", "alpha"} else "discover"
        try:
            if received is None:
                catalog = series_catalog_page(browse_mode, page, letter)
            else:
                catalog = series_catalog_page(browse_mode, page, letter, received=received)
        except SeriesCatalogColdLoadLimit as exc:
            raise HTTPException(409, {
                "code": "series_catalog_pending", "message": str(exc),
            }, headers={"Retry-After": "1"}) from exc
        return {**catalog, "direct_series": None, "mode": browse_mode}

    def _catalog_with_library():
        data = _work()
        results = [_series_entry_to_dict(entry) for entry in data["entries"]]
        client = get_jellyfin_client()
        if client.configured:
            with state.jellyfin_cache_lock:
                library = list(state.jellyfin_series or []) if state.jellyfin_series_available else None
            if library is not None:
                for item in results:
                    matches = client.series_ids_for(item["title"], tmdb_id=item.get("tmdb_id"),
                                                   aliases=item.get("aliases") or (), items=library)
                    if matches is not None:
                        item["in_jellyfin"] = bool(matches)
                        item["jellyfin_status"] = "owned" if matches else "missing"
        if data.get("direct_series") is not None:
            data = {**data, "direct_series": series_details_for_viewer(
                data["direct_series"], watchlist_viewer(request, required=False),
            )}
        return data, results

    data, results = await run_in_threadpool(_catalog_with_library)
    if data["mode"] == "search":
        results = inject_monster_search_results(query, results)
    return {
        "results": results,
        "direct_series": data["direct_series"],
        "mode": data["mode"],
        "page": data["page"],
        "has_more": data["has_more"],
        "last_page_full": data["has_more"],
        "sources": data["sources"],
        **({"partial_page": data.get("partial_page", False)} if received is not None else {}),
    }


class SeriesLoadBody(BaseModel):
    sample_slug: str
    base_slug: str = ""
    refresh_jellyfin: bool = False
    defer_checks: bool = False
    progressive: bool = False


class MonsterSeriesLoadBody(BaseModel):
    tmdb_id: int
    refresh_jellyfin: bool = False
    defer_checks: bool = False
    progressive: bool = False


class HuhuEpisodeLanguagesBody(BaseModel):
    slugs: list[str] = Field(min_length=1, max_length=30)


class SeriesEpisodeLanguagesBody(BaseModel):
    provider: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")
    slugs: list[str] = Field(min_length=1, max_length=30)
    probe_id: str = Field(default="", max_length=64, pattern=r"^[a-zA-Z0-9_-]*$")
    attempt: int = Field(default=0, ge=0, le=2)
    title: str = Field(default="", max_length=500)
    aliases: list[str] = Field(default_factory=list, max_length=12)
    tmdb_id: int | None = Field(default=None, gt=0)
    content_languages: list[str] | None = Field(default=None, min_length=1, max_length=2)


class SeriesJellyfinEpisodeBody(BaseModel):
    slug: str = Field(min_length=1, max_length=240)
    season: int = Field(ge=0, le=100)
    episode: int = Field(ge=0, le=10000)


class SeriesJellyfinStatusBody(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    tmdb_id: int | None = None
    aliases: list[str] = Field(default_factory=list, max_length=30)
    episodes: list[SeriesJellyfinEpisodeBody] = Field(max_length=2000)
    force: bool = False


class AniWorldPosterBody(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=50)


class ReleasesConfigBody(BaseModel):
    api_key: str = Field(default="", max_length=512, pattern=r"^[^\s]*$")
    region: str = Field(default="de", pattern=r"^(de|at|ch|us|gb)$")
    remove_key: bool = False


@router.get("/api/releases/config")
async def api_releases_config():
    cfg = await run_in_threadpool(appconfig.load_releases)
    return {"has_api_key": bool(cfg["api_key"]), "region": cfg["region"]}


@router.post("/api/releases/config")
async def api_releases_config_save(body: ReleasesConfigBody):
    cfg = await run_in_threadpool(appconfig.load_releases)
    key = "" if body.remove_key else body.api_key or cfg["api_key"]
    if not await run_in_threadpool(appconfig.save_releases, key, body.region):
        raise HTTPException(500, "Release-Einstellungen konnten nicht gespeichert werden.")
    return {"has_api_key": bool(key), "region": body.region}


def _release_localization():
    client = get_tmdb_client()
    ui_language = appconfig.load_ui_language()
    localization_key = f"{ui_language}:{'tmdb' if client.configured else 'none'}"

    def localize(entries: list[dict]) -> list[dict]:
        if ui_language != "de":
            return entries
        localized = {}
        futures = {}
        if client.configured:
            for entry in entries:
                identity = (entry.get("media_type"), entry.get("tmdb_id"))
                if identity[1] and identity not in futures:
                    futures[identity] = _TMDB_METADATA_POOL.submit(
                        client.release_summary_by_id, *identity,
                    )
            for identity, future in futures.items():
                try:
                    localized[identity] = future.result()
                except Exception:
                    localized[identity] = None
        for entry in entries:
            metadata = localized.get((entry.get("media_type"), entry.get("tmdb_id")))
            # Never show the provider's explicitly English overview in German.
            entry["overview"] = str((metadata or {}).get("description") or "")[:1200]
            if metadata and metadata.get("cover_url"):
                entry["poster"] = safe_image(metadata["cover_url"])
            entry["overview_language"] = "de"
        return entries

    return localize, localization_key


def _release_response(cfg: dict, refresh: bool = False) -> dict:
    localize, localization_key = _release_localization()
    payload = release_service().get(
        cfg, refresh, localize, localization_key,
    )
    if localization_key.startswith("de:"):
        for entry in payload.get("entries", []):
            if entry.get("overview_language") != "de":
                entry["overview"] = ""
    return payload


@router.get("/api/releases")
async def api_movie_releases():
    cfg = await run_in_threadpool(appconfig.load_releases)
    return await run_in_threadpool(_release_response, cfg)


@router.post("/api/releases/test")
async def api_releases_test():
    cfg = await run_in_threadpool(appconfig.load_releases)
    return await run_in_threadpool(_release_response, cfg, True)


class ReleaseCheckBody(BaseModel):
    id: str = Field(min_length=1, max_length=200)


@router.post("/api/releases/check")
async def api_release_check(body: ReleaseCheckBody):
    cfg = await run_in_threadpool(appconfig.load_releases)
    if not cfg["api_key"]:
        raise HTTPException(400, "Release-Datenquelle zuerst einrichten.")

    def _search(entry: dict) -> list[dict]:
        if entry.get("media_type") != "series":
            return _tmdb_search_results(entry["title"])
        tmdb_id = entry.get("tmdb_id")
        if not tmdb_id:
            return []
        client = get_tmdb_client()
        matches = []
        for candidate in search_series_candidates(entry["title"]):
            title = strip_source_suffix(candidate.title)
            year = str(candidate.year or entry.get("year") or "")
            if not client.series_matches_id(title, tmdb_id, year):
                continue
            matches.append({
                **asdict(candidate),
                "title": title,
                "tmdb_id": tmdb_id,
                "media_type": "series",
            })
        return matches

    try:
        return await run_in_threadpool(lambda: release_service().check(cfg, body.id, _search))
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/api/v1/series-calendar")
@router.get("/api/series-calendar")
async def api_series_calendar(refresh: bool = False, request: Request = None):
    """Persistenter SerienStream-Sendeplan ohne Abhängigkeit von Provider-Sessions."""
    def _work():
        payload = get_series_calendar_service().get(force=refresh)
        user_id = watchlist_viewer(request, required=False)
        with state.watchlist_lock:
            subscribed_slugs = {
                str(item.get("base_slug") or "") for item in state.watchlist
                if isinstance(item, dict) and owns_watchlist_entry(item, user_id)
            }
        days = []
        for day in payload.get("days", []):
            entries = [
                {**entry, "subscribed": entry["base_slug"] in subscribed_slugs}
                for entry in day.get("entries", [])
            ]
            days.append({"date": day.get("date", ""), "entries": entries})
        return {**payload, "days": days, "disabled": False}

    return await run_in_threadpool(_work)


@router.post("/api/v1/series/jellyfin-status")
@router.post("/api/series/jellyfin-status")
async def api_series_jellyfin_status(body: SeriesJellyfinStatusBody):
    return await _bounded_library_work(("series", body.model_dump_json()), lambda: _series_jellyfin_status(
        body.title,
        tmdb_id=body.tmdb_id or "",
        aliases=body.aliases,
        episodes=[item.model_dump() for item in body.episodes],
        force=body.force,
    ))


@router.post("/api/v1/series/monster-tmdb-load")
@router.post("/api/series/monster-tmdb-load")
async def api_monster_tmdb_series_load(body: MonsterSeriesLoadBody, request: Request = None):
    item = monster_tmdb_series(body.tmdb_id)
    if item is None:
        raise HTTPException(404, "Unbekannte Monster-TMDB-Serie.")

    def _work():
        # Diese Erweiterung lädt absichtlich nur die exakt zugeordnete
        # SerienStream-Staffel. Die Root-Anthologie und die übrigen Staffeln
        # werden hier nie angefasst.
        try:
            source_episodes = list(
                get_sto_scraper()._load_season("monster-2022", item.source_season)
                or []
            )
        except Exception as exc:
            log(
                f"Monster-TMDB {item.tmdb_id}: SerienStream Staffel "
                f"{item.source_season} nicht ladbar: {exc}",
                "warn",
            )
            return None
        if not source_episodes:
            log(
                f"Monster-TMDB {item.tmdb_id}: SerienStream Staffel "
                f"{item.source_season} lieferte keine Episoden.",
                "warn",
            )
            return None

        client = get_tmdb_client()
        metadata = {}
        if client.configured:
            try:
                metadata = client.series_by_id(item.tmdb_id, item.fallback_title) or {}
            except Exception as exc:
                log(
                    f"TMDB-Metadaten für Monster-ID {item.tmdb_id} nicht ladbar: {exc}",
                    "warn",
                )

        title = str(metadata.get("title") or item.fallback_title)
        virtual_episodes = [
            SeriesEpisode(
                season=1,
                episode=episode.episode,
                slug=f"{item.virtual_base_slug}-s01e{episode.episode:02d}",
                url=episode.url,
                release_name=episode.release_name,
                release_at=episode.release_at,
                release_label=episode.release_label,
                content_languages=episode.content_languages,
            )
            for episode in source_episodes
        ]
        series = FilmpalastSeries(
            title=title,
            base_slug=item.virtual_base_slug,
            url=item.source_url,
            cover_url=str(metadata.get("cover_url") or ""),
            description=str(metadata.get("description") or ""),
            genres=list(metadata.get("genres") or []),
            seasons={1: virtual_episodes},
        )
        state.series_cache[item.virtual_base_slug] = series

        payload = series_to_dict(
            series,
            refresh_jellyfin=False,
            defer_checks=body.defer_checks,
        )
        if metadata:
            for field in (
                "title", "year", "first_air_date", "runtime", "cover_url",
                "backdrop_url", "description", "genres", "original_title",
                "rating", "vote_count", "status", "trailer", "cast", "creators",
                "networks", "original_language", "countries",
                "production_companies", "similar_titles", "tmdb_url",
            ):
                if metadata.get(field):
                    payload[field] = metadata[field]

        payload["tmdb_id"] = item.tmdb_id
        payload["base_slug"] = item.virtual_base_slug
        payload["url"] = item.source_url
        payload["special_series"] = "monster_tmdb"
        payload["provider"] = "serienstream"
        payload["provider_label"] = "Serienstream"
        payload["metadata_source"] = "TMDB"
        payload["monster_source_season"] = item.source_season

        counts = metadata.get("season_episode_counts") or {}
        logical_count = counts.get("1") or counts.get(1)
        if logical_count:
            payload["season_episode_counts"] = {"1": logical_count}

        if not body.defer_checks:
            aliases = list(dict.fromkeys(filter(None, (
                metadata.get("title", ""),
                metadata.get("original_title", ""),
                item.fallback_title,
            ))))
            status = _series_jellyfin_status(
                title,
                tmdb_id=item.tmdb_id,
                aliases=aliases,
                episodes=[
                    {
                        "slug": episode.slug,
                        "season": 1,
                        "episode": episode.episode,
                    }
                    for episode in virtual_episodes
                ],
                force=body.refresh_jellyfin,
            )
            payload["jellyfin_configured"] = bool(status["configured"])
            payload["jellyfin_pending"] = False
            payload["jellyfin_available"] = bool(status["available"])
            payload["jellyfin_stale"] = bool(status["stale"])
            payload["jellyfin_checked_at"] = float(status["checked_at"] or 0)
            for season in payload.get("seasons") or []:
                for episode in season.get("episodes") or []:
                    episode["in_jellyfin"] = bool(
                        status["episodes"].get(episode.get("slug", ""))
                    )
        return payload

    payload = (await run_in_threadpool(_work) if body.defer_checks else
               await _bounded_series_detail_work(("monster", body.tmdb_id, body.refresh_jellyfin), _work,
                                                 progressive=body.progressive))
    if payload is None:
        raise HTTPException(
            502,
            f"Monster Staffel {item.source_season} konnte bei Serienstream nicht geladen werden.",
        )
    return await run_in_threadpool(
        lambda: series_details_for_viewer(payload, watchlist_viewer(request, required=False)),
    )


@router.post("/api/v1/series/load")
@router.post("/api/series/load")
async def api_series_load(body: SeriesLoadBody, request: Request = None):
    def _work():
        series = state.series_cache.get(body.base_slug) if body.base_slug else None
        source_refresh_failed = False
        if series is not None and getattr(state.series_cache, "needs_refresh", lambda _key: False)(series.base_slug):
            try:
                fresh = get_series_for_value(body.sample_slug or series.url)
                if fresh is None or not fresh.all_episodes:
                    raise RuntimeError("Leerer Quellenstand")
            except Exception as exc:
                source_refresh_failed = True
                state.series_cache.refresh_failed(series.base_slug)
                log(f"Serienquelle für «{series.title}» nicht aktualisiert: {exc}", "warn")
            else:
                series = merge_series_snapshots(series, fresh)
                state.series_cache[series.base_slug] = series
        if series is None:
            series = get_series_for_value(body.sample_slug)
        if series is None:
            return None, None
        payload = series_to_dict(
            series,
            refresh_jellyfin=body.refresh_jellyfin,
            defer_checks=body.defer_checks,
        )
        missing_seasons = set() if body.defer_checks or source_refresh_failed else series_payload_missing_seasons(payload)
        if missing_seasons:
            log(
                f"Serienstruktur für «{series.title}» unvollständig "
                f"(fehlende Staffeln: {sorted(missing_seasons)}) – Provider wird erneut gelesen.",
                "warn",
            )
            fresh = get_series_for_value(body.sample_slug or series.url)
            series = merge_series_snapshots(series, fresh)
            if series is not None:
                payload = series_to_dict(
                    series,
                    refresh_jellyfin=body.refresh_jellyfin,
                    defer_checks=False,
                )
                missing_seasons = series_payload_missing_seasons(payload)
        if missing_seasons:
            # Einen unvollständigen Snapshot niemals sechs Stunden festhalten.
            state.series_cache.pop(series.base_slug, None)
        else:
            state.series_cache[series.base_slug] = series
        return series, payload

    if body.defer_checks and not body.progressive:
        series, payload = await run_in_threadpool(_work)
    else:
        # A progressive UI request must never occupy an HTTP worker while
        # waiting for a slow provider, even when Jellyfin checks are deferred.
        series, payload = await _bounded_series_detail_work(
            ("catalog", body.base_slug or body.sample_slug, body.refresh_jellyfin,
             body.defer_checks), _work, progressive=body.progressive,
        )
    if series is None:
        raise HTTPException(404, "Serie nicht gefunden.")
    return await run_in_threadpool(
        lambda: series_details_for_viewer(payload, watchlist_viewer(request, required=False)),
    )


def _check_serienstream_episode_cooldown() -> None:
    health = getattr(state, "provider_health", None)
    if health is not None and not health.routing_allowed("serienstream"):
        raise RuntimeError("SerienStream befindet sich im Provider-Cooldown")


def episode_languages_for_slug(provider: str, slug: str) -> list[str]:
    if provider == "huhu":
        with state.huhu_lock:
            values = get_huhu_scraper().get_episode_languages(slug)
        return sorted({normalize_content_language(value) for value in values if normalize_content_language(value)})
    if provider == "serienstream":
        _check_serienstream_episode_cooldown()
    movie = load_movie_for_slug(slug)
    if movie is None or not getattr(movie, "hosters", None):
        raise RuntimeError("Episodenquellen konnten nicht geladen werden.")
    return sorted({normalize_content_language(getattr(hoster, "audio_language", "")
                                             or getattr(hoster, "language", ""))
                   for hoster in (getattr(movie, "hosters", None) or [])
                   if normalize_content_language(getattr(hoster, "audio_language", "")
                                                 or getattr(hoster, "language", ""))})


EPISODE_PRIMARY_WAIT_SECONDS = 4
EPISODE_PROBE_BUDGET_SECONDS = 8


@router.get("/api/series/episode-probe/{probe_id}")
async def api_series_episode_probe_progress(probe_id: str):
    from features.episode_probe_progress import probe_progress
    rows = probe_progress.snapshot(probe_id)
    return {"providers": [{**row, "label": PROVIDER_LABELS.get(row["provider"], row["provider"])} for row in rows]}


@router.post("/api/v1/series/episode-languages")
@router.post("/api/series/episode-languages")
async def api_series_episode_languages(body: SeriesEpisodeLanguagesBody):
    provider = body.provider.strip().casefold()
    active_series = await run_in_threadpool(provider_priority, "series")
    enabled_series = getattr(state, "provider_enabled", {}).get("series", active_series)
    if provider not in active_series and provider not in enabled_series:
        raise HTTPException(409, f"{provider} ist in den Serienquellen deaktiviert.")
    slugs = list(dict.fromkeys(body.slugs))
    if body.content_languages is not None and any(
        value not in {"de", "en"} for value in body.content_languages
    ):
        raise HTTPException(400, "Unbekannte Downloadsprache.")
    if any(
        provider_for_value(slug) != provider or parse_episode_slug(slug) is None
        for slug in slugs
    ):
        raise HTTPException(400, "Episoden passen nicht zur gewählten Quelle.")

    def _work():
        from api.api_library_router import (
            record_watchlist_episode_language_pending,
            record_watchlist_episode_languages,
        )
        from application_services.content_language_policy import _source_languages
        from application_services.download_lifecycle import find_episode_fallbacks
        from application_services.media_identity import _norm_title
        from features.episode_language_probe import language_probes
        from features.episode_probe_progress import probe_progress
        from features.episode_source_probe import episode_source_providers, episode_source_probes
        from providers.catalog import PROVIDER_CATALOG
        from providers.models import FilmpalastMovie

        probe_progress.start(body.probe_id)
        from media.rejected_episode_audio import huhu_episode_rejected
        languages, pending, source_providers = {}, [], {}
        rejected_huhu = {slug for slug in slugs if huhu_episode_rejected(slug, body.tmdb_id)}
        first_base = parse_episode_slug(slugs[0])[0]
        preferences = getattr(state, "subscription_content_languages", {})
        desired = subscription_content_languages(
            {"base_slug": first_base}, body.content_languages or state.content_languages, preferences,
        )
        enabled = {normalize_content_language(value) for value in desired}
        enabled.discard("")
        active = episode_source_providers(provider_priority("series"), provider_priority("anime"))
        if "serienstream" in enabled_series and "serienstream" not in active:
            active = (*active, "serienstream")
        alternatives = tuple(key for key in active if key != provider and provider_supports_languages(key, enabled))
        # The catalog already loaded the real title; client context also covers
        # TMDB previews. Every fallback still requires an exact title/ID match.
        series = getattr(state, "series_cache", {}).get(first_base)
        title = str(getattr(series, "title", "") or body.title).strip()
        deadline = time.monotonic() + EPISODE_PROBE_BUDGET_SECONDS
        def submit_primary(slug):
            if provider == "huhu" and slug in rejected_huhu:
                probe_progress.update(body.probe_id, slug, provider, "language_rejected")
                return None
            future = language_probes.submit((provider, slug, tuple(sorted(enabled))),
                lambda: episode_languages_for_slug(provider, slug),
                retry_unmatched=(lambda values: bool(set(values) & enabled)) if body.attempt else None, provider=provider)
            probe_progress.update(body.probe_id, slug, provider, "checking" if future is not None else "waiting", future=future)
            return future

        def read_primary(slug, future):
            if provider == "huhu" and slug in rejected_huhu:
                return []
            if future is not None and future.done():
                try:
                    values = future.result()
                    probe_progress.update(body.probe_id, slug, provider,
                        "found" if set(values) & enabled else "no_match" if values else "retry")
                    return values
                except Exception:
                    probe_progress.update(body.probe_id, slug, provider, "retry")
            return None

        def search_alternates(slug, alternatives, timeout):
            if not title or not alternatives:
                return [], False
            _, season, episode = parse_episode_slug(slug)
            key = (slug, title, tuple(body.aliases), body.tmdb_id, alternatives, tuple(sorted(enabled)))
            def lookup(source):
                if source == "huhu" and slug in rejected_huhu:
                    return []
                if source == "serienstream":
                    _check_serienstream_episode_cooldown()
                if body.attempt:
                    # Recheck short-lived catalog misses, preserving hits and
                    # provider cooldowns rather than repeating cached absence.
                    lock = getattr(state, "fallback_series_cache_lock", None)
                    cache = getattr(state, "fallback_series_cache", None)
                    if lock is not None and cache is not None:
                        with lock:
                            keys = {f"{source}:{_norm_title(value)}" for value in (title, *body.aliases)}
                            for cache_key in keys:
                                cached = cache.get(cache_key)
                                if cached and cached[1] is None:
                                    cache.pop(cache_key, None)
                found = find_episode_fallbacks(title, season, episode, aliases=tuple(body.aliases),
                    source_slug=slug, excluded_providers=set(PROVIDER_CATALOG) - {source}, limit=1,
                    tmdb_id=str(body.tmdb_id or ""), raise_on_error=True, content_languages=enabled)
                error = getattr(state, "fallback_provider_errors", {}).get(source)
                if error and error[0] > time.time():
                    raise RuntimeError("Serienquelle vorübergehend nicht erreichbar")
                return found
            def on_jobs(jobs):
                for source, future in jobs.items():
                    probe_progress.update(body.probe_id, slug, source, "waiting", future=future)
            sources, still_searching = episode_source_probes.search(key, alternatives, lookup,
                timeout=max(0, timeout), on_jobs=on_jobs,
                retry_unmatched=(lambda found: any(_source_languages(movie) & enabled for movie in found)) if body.attempt else None)

            if slug in rejected_huhu:
                sources = [source for source in sources if source.provider != "huhu"]
                if "huhu" in alternatives:
                    probe_progress.update(body.probe_id, slug, "huhu", "language_rejected")
            return sources, still_searching

        ordinary = tuple(key for key in alternatives if key != "serienstream")
        reserve = tuple(key for key in alternatives if key == "serienstream")
        primary = {slug: submit_primary(slug) for slug in slugs} if provider != "serienstream" else {}
        if primary:
            wait([future for future in primary.values() if future is not None],
                 timeout=min(EPISODE_PRIMARY_WAIT_SECONDS, max(0, deadline - time.monotonic())))
        evidence = {slug: read_primary(slug, primary.get(slug)) for slug in slugs}
        unresolved = [slug for slug in slugs if not set(evidence[slug] or []) & enabled]
        for slug in unresolved:
            search_alternates(slug, ordinary, 0)
        matched, searching = {}, {}
        ordinary_deadline = deadline - (min(2, EPISODE_PROBE_BUDGET_SECONDS / 2)
                                        if provider == "serienstream" or reserve else 0)
        for slug in unresolved:
            sources, searching[slug] = search_alternates(slug, ordinary, ordinary_deadline - time.monotonic())
            if provider != "serienstream" and evidence[slug] is None:
                evidence[slug] = read_primary(slug, primary.get(slug))
            matched[slug] = [source for source in sources if source.hosters and _source_languages(source) & enabled]
        unresolved = [slug for slug in unresolved if not matched[slug] and not set(evidence[slug] or []) & enabled]
        if provider == "serienstream":
            primary = {slug: submit_primary(slug) for slug in unresolved}
            wait([future for future in primary.values() if future is not None],
                 timeout=min(EPISODE_PRIMARY_WAIT_SECONDS, max(0, deadline - time.monotonic())))
            for slug in unresolved:
                evidence[slug] = read_primary(slug, primary[slug])
        elif reserve:
            for slug in unresolved:
                search_alternates(slug, reserve, 0)
            for slug in unresolved:
                sources, reserve_pending = search_alternates(slug, reserve, deadline - time.monotonic())
                searching[slug] |= reserve_pending
                matched[slug] = [source for source in sources if source.hosters and _source_languages(source) & enabled]

        for slug in slugs:
            values = evidence[slug]
            matching = matched.get(slug, [])
            if matching:
                for source in matching:
                    probe_progress.update(body.probe_id, slug, source.provider, "found")
                values = sorted(set(values or []) | {language for source in matching for language in _source_languages(source)})
                source_providers[slug] = list(dict.fromkeys(source.provider for source in matching if source.provider))
                _, season, episode = parse_episode_slug(slug)
                cache = getattr(state, "movie_source_cache", None)
                cache_lock = getattr(state, "movie_source_cache_lock", None)
                if cache is not None and cache_lock is not None:
                    # Preserve the logical episode identity. Queue preparation
                    # consumes these alternate sources through its existing path.
                    placeholder = FilmpalastMovie(title=f"{title} S{season:02d}E{episode:02d}", url=slug, provider=provider)
                    with cache_lock:
                        cache[slug] = [placeholder, *matching]
            if values is not None:
                languages[slug] = values
            if (not values and slug not in rejected_huhu) or (searching.get(slug) and not set(values) & enabled):
                pending.append(slug)
            elif series is not None and parse_episode_slug(slug)[0] == first_base and set(values) & enabled:
                language_probes.record_release(slug, values)
        record_watchlist_episode_languages({slug: values for slug, values in languages.items() if values and slug not in pending})
        record_watchlist_episode_language_pending(pending)
        payload = {"available": {slug: bool(set(values) & enabled) for slug, values in languages.items()},
                   "languages": languages, "selected_content_languages": sorted(enabled)}
        payload["waiting_for_language"] = [
            slug for slug in rejected_huhu if not set(languages.get(slug) or []) & enabled
        ]
        if pending:
            payload["pending"] = list(dict.fromkeys(pending))
        if source_providers:
            payload["source_providers"] = source_providers
        if body.probe_id:
            payload["progress"] = [{**row, "label": PROVIDER_LABELS.get(row["provider"], row["provider"])}
                                   for row in probe_progress.snapshot(body.probe_id)]
        return payload

    try:
        return await run_in_threadpool(_work)
    except Exception as exc:
        log(f"Episodensprachen für {provider} konnten nicht geprüft werden: {exc}", "warn")
        raise HTTPException(502, "Sprachprüfung ist gerade nicht verfügbar.") from exc


@router.post("/api/v1/series/huhu-episode-languages")
@router.post("/api/series/huhu-episode-languages")
async def api_huhu_episode_languages(body: HuhuEpisodeLanguagesBody):
    if "huhu" not in (await run_in_threadpool(provider_priority, 'series')):
        raise HTTPException(409, "HUHU ist in den Serienquellen deaktiviert.")
    slugs = list(dict.fromkeys(body.slugs))
    if any(
        not slug.startswith("huhu:") or parse_episode_slug(slug) is None
        for slug in slugs
    ):
        raise HTTPException(400, "Nur HUHU-Episoden können hier geprüft werden.")
    def _work():
        available = {}
        languages = {}
        scraper = get_huhu_scraper()
        for slug in slugs:
            with state.huhu_lock:
                source_languages = scraper.get_episode_languages(slug)
            languages[slug] = list(source_languages)
            # HUHU wird als deutsche Quelle geführt. Deshalb ist nur eine
            # ausdrücklich als deutsch gemeldete Quelle auswählbar.
            available[slug] = "de" in source_languages
        return {"available": available, "languages": languages}

    try:
        return await run_in_threadpool(_work)
    except Exception as exc:
        log(f"HUHU-Episodensprachen konnten nicht geprüft werden: {exc}", "warn")
        raise HTTPException(502, "HUHU-Sprachprüfung ist gerade nicht verfügbar.") from exc


# ── Anime ───────────────────────────────────────────────────────────────────
@router.get("/api/v1/anime")
@router.get("/api/anime")
async def api_anime(
    mode: str = "latest",
    query: str = "",
    page: int = 1,
):
    if page < 1 or page > 50:
        raise HTTPException(400, "Seite muss zwischen 1 und 50 liegen.")
    if "mkissa" not in (await run_in_threadpool(provider_priority, 'anime')):
        return {
            "results": [],
            "mode": mode,
            "page": 1,
            "has_more": False,
            "total": 0,
            "disabled": True,
            "disabled_reason": (
                "MKissa ist pausiert. Aktiviere englische Inhalte und die "
                "Anime-Quelle in den Einstellungen."
            ),
        }
    browse_mode = mode if mode in {"search", "latest", "popular", "trending"} else "latest"
    if browse_mode == "search" and not query.strip():
        return {
            "results": [],
            "mode": browse_mode,
            "page": 1,
            "has_more": False,
            "total": 0,
            "disabled": False,
        }

    def _work():
        with state.mkissa_lock:
            return get_mkissa_scraper().browse(
                mode=browse_mode,
                query=query,
                page=page,
                limit=50,
            )

    try:
        payload = await run_in_threadpool(_work)
    except Exception as exc:
        log(f"MKissa-Katalog fehlgeschlagen: {exc}", "warn")
        raise HTTPException(502, f"MKissa ist gerade nicht erreichbar: {exc}") from exc
    return {
        **payload,
        "mode": browse_mode,
        "disabled": False,
        "provider": "mkissa",
        "provider_label": PROVIDER_LABELS["mkissa"],
        "content_language": provider_content_language("mkissa"),
        "provider_content_languages": list(provider_content_languages("mkissa")),
    }


@router.get("/api/v1/anime/{anime_id}")
@router.get("/api/anime/{anime_id}")
async def api_anime_detail(
    anime_id: str,
    translation: str = "",
    episode_page: int = 1,
):
    if "mkissa" not in (await run_in_threadpool(provider_priority, 'anime')):
        raise HTTPException(
            409,
            "MKissa ist in den Quellen oder über die Inhaltssprache deaktiviert.",
        )
    requested_track = str(translation or "").strip().casefold()

    def _work():
        with state.mkissa_lock:
            anime = get_mkissa_scraper().get_anime(anime_id)
        available = anime.translations
        track = requested_track if requested_track in available else (
            "dub" if available.get("dub") else
            "sub" if available.get("sub") else
            next(iter(available), "")
        )
        if not track:
            raise LookupError("MKissa meldet keine verfügbaren Episoden.")
        episodes = anime_episode_page(
            anime,
            track,
            page=episode_page,
            page_size=100,
        )
        for episode in episodes["episodes"]:
            slug = episode["slug"]
            episode["queued"] = slug in state.picked
            episode["downloaded"] = bool(
                _existing_valid_episode_path(
                    anime.title,
                    1,
                    int(episode["number"]),
                )
            )
        return {
            **anime.public_dict(),
            "translation": track,
            "content_language": provider_track_language("mkissa", track),
            "translation_labels": {
                "dub": "English Dub",
                "sub": "English Sub",
                "raw": "Japanese Raw",
            },
            **episodes,
        }

    try:
        return await run_in_threadpool(_work)
    except (LookupError, ValueError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        log(f"MKissa-Details fehlgeschlagen: {exc}", "warn")
        raise HTTPException(502, f"MKissa-Details sind nicht verfügbar: {exc}") from exc


# ── AniWorld (deutscher Anime-Bereich) ─────────────────────────────────────
@router.get("/api/v1/aniworld")
@router.get("/api/aniworld")
async def api_aniworld(
    mode: str = "latest",
    query: str = "",
    page: int = 1,
    letter: str = "",
    genre: str = "",
):
    if page < 1 or page > 50:
        raise HTTPException(400, "Seite muss zwischen 1 und 50 liegen.")
    if reason := await run_in_threadpool(aniworld_unavailable_reason):
        disabled = "aniworld" not in state.provider_enabled.get("anime", []) or not provider_supports_languages("aniworld", state.content_languages)
        if disabled or mode != "search" or not await run_in_threadpool(lambda: getattr(get_aniworld_scraper(), "has_cached_catalog", lambda: False)()):
            return {
                "results": [], "mode": mode, "page": 1, "has_more": False,
                "total": 0, "disabled": disabled,
                "disabled_reason": reason,
                "temporarily_unavailable": (await run_in_threadpool(state.provider_health.status, "aniworld"))["state"] != "healthy",
            }
    browse_mode = mode if mode in {
        "search", "latest", "popular", "trending", "updates", "catalog",
    } else "latest"
    if browse_mode == "search" and not query.strip():
        return {
            "results": [], "mode": browse_mode, "page": 1,
            "has_more": False, "total": 0, "disabled": False,
        }

    def _work():
        with state.aniworld_lock:
            if reason and browse_mode == "search":
                return get_aniworld_scraper().search_cached(query, page=page, limit=22)
            return get_aniworld_scraper().browse(
                mode=browse_mode,
                query=query,
                page=page,
                limit=24 if browse_mode == "catalog" else 22,
                letter=letter,
                genre=genre,
            )

    try:
        payload = await run_in_threadpool(_work)
    except Exception as exc:
        log(f"AniWorld-Katalog fehlgeschlagen: {exc}", "warn")
        raise HTTPException(502, "AniWorld ist gerade nicht erreichbar. Bitte später erneut versuchen.") from exc
    return {
        **payload,
        "mode": browse_mode,
        "disabled": False,
        "provider": "aniworld",
        "notice": payload.get("notice") or ("Suche im gespeicherten AniWorld-Katalog; die Quelle ist vorübergehend nicht erreichbar." if reason else ""),
        "provider_label": PROVIDER_LABELS["aniworld"],
        "content_language": provider_content_language("aniworld"),
        "provider_content_languages": list(provider_content_languages("aniworld")),
    }


@router.post("/api/v1/aniworld/posters")
@router.post("/api/aniworld/posters")
async def api_aniworld_posters(body: AniWorldPosterBody):
    if reason := await run_in_threadpool(aniworld_unavailable_reason):
        raise HTTPException(409, reason)
    anime_ids = list(dict.fromkeys(
        str(anime_id or "").strip() for anime_id in body.ids if anime_id
    ))[:50]

    def _work():
        with state.aniworld_lock:
            return get_aniworld_scraper().get_posters(anime_ids)

    try:
        posters = await run_in_threadpool(_work)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        log(f"AniWorld-Poster fehlgeschlagen: {exc}", "warn")
        raise HTTPException(502, "AniWorld-Poster sind gerade nicht verfügbar.") from exc
    return {"posters": posters, "provider": "aniworld"}


@router.get("/api/v1/aniworld/{anime_id}")
@router.get("/api/aniworld/{anime_id}")
async def api_aniworld_detail(
    anime_id: str,
    translation: str = "",
    episode_page: int = 1,
    season: int | None = None,
):
    if reason := await run_in_threadpool(aniworld_unavailable_reason):
        raise HTTPException(409, reason)
    requested_track = str(translation or "").strip().casefold()

    def _work():
        with state.aniworld_lock:
            anime = get_aniworld_scraper().get_anime(anime_id)
        enabled_languages = set(appconfig.normalize_content_languages(
            state.content_languages,
        ))
        available = {
            track: count for track, count in anime.translations.items()
            if provider_track_language("aniworld", track) in enabled_languages
            or (track == "sub" and "de" in enabled_languages)
        }
        track = requested_track if requested_track in available else (
            "dub" if available.get("dub") else
            "sub" if available.get("sub") else
            "eng" if available.get("eng") else ""
        )
        if not track:
            raise LookupError(
                "AniWorld meldet keine Episoden in den aktivierten Stream-Sprachen."
            )
        episodes = aniworld_episode_page(
            anime,
            track,
            page=episode_page,
            page_size=5000,
            season=season,
        )
        for episode in episodes["episodes"]:
            slug = episode["slug"]
            episode["queued"] = slug in state.picked
            episode["downloaded"] = bool(_existing_valid_episode_path(
                anime.title, int(episode["season"]), int(episode["number"]),
            ))
        payload = anime.public_dict()
        payload["translations"] = available
        payload["content_languages"] = list(dict.fromkeys(
            provider_track_language("aniworld", track) for track in available
        ))
        payload["content_language"] = provider_track_language("aniworld", track)
        payload["episode_count"] = max(available.values(), default=0)
        payload["latest_tracks"] = [
            track for track in payload["latest_tracks"] if track in available
        ]
        return {
            **payload,
            "translation": track,
            "translation_labels": {track: label for track, label in {
                "dub": "Deutsch Dub",
                "sub": "Japanisch · deutsche Untertitel",
                "eng": "Englisch",
            }.items() if track in available},
            **episodes,
        }

    try:
        return await run_in_threadpool(_work)
    except (LookupError, ValueError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        log(f"AniWorld-Details fehlgeschlagen: {exc}", "warn")
        raise HTTPException(502, "AniWorld konnte die Folgen gerade nicht laden. Bitte erneut versuchen.") from exc
