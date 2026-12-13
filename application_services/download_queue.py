"""Queue execution, existing-media checks, and download scheduling services."""
# Runtime service publication is intentionally invisible to static name resolution.
# ruff: noqa: F821

from application_services.runtime import (
    import_backend_namespace,
    publish_service,
)

from application_services.jellyfin_local_index import uses_index
from providers.catalog import provider_supports_languages, selected_episode_language

globals().update(import_backend_namespace())


def _existing_valid_movie_path(out_root: Path, movie: FilmpalastMovie) -> Optional[Path]:
    """Findet eine bereits vollständig geladene Filmdatei dieses Titels."""
    titles = [clean_movie_title(movie.title)]
    if movie.title not in titles:
        titles.append(movie.title)
    checked: set = set()
    video_suffixes = {".mp4", ".mkv", ".webm", ".avi", ".mov", ".m4v"}
    for title in titles:
        expected = out_root / build_movie_filename(title, movie.year)
        try:
            candidates = expected.parent.glob(expected.stem + ".*")
            for candidate in candidates:
                if candidate in checked or candidate.suffix.casefold() not in video_suffixes:
                    continue
                checked.add(candidate)
                valid, detail = validate_media_file(candidate)
                if valid:
                    log(f"  Bereits vollständig vorhanden: {candidate.name} ({detail})")
                    return candidate
                log(f"  Vorhandene Datei ist ungültig und wird ersetzt: {candidate.name} ({detail})", "warn")
        except OSError as exc:
            log(f"  Vorhandene Filmdatei konnte nicht geprüft werden: {exc}", "warn")
    return None


def _movie_subscription_download_finished(
    movie_slug: str, out_path: Path, quality: str,
) -> None:
    """Bucht ein erfolgreiches Upgrade und entfernt erst danach die alte Datei."""
    changed = False
    subscription = None
    old_media_path = ""
    with state.movie_subscriptions_lock:
        subscription = next(
            (
                entry for entry in state.movie_subscriptions
                if entry.get("pending_slug") == movie_slug
                or entry.get("source_slug") == movie_slug
            ),
            None,
        )
        if subscription is None:
            return
        rank = movie_quality_rank(quality)
        subscription["current_quality_rank"] = max(
            int(subscription.get("current_quality_rank") or 0), rank,
        )
        subscription["current_quality"] = quality or (
            f"{rank}p" if rank else "Qualität unbekannt"
        )
        subscription["pending_slug"] = ""
        subscription["last_error"] = ""
        subscription["upgrade_available_rank"] = 0
        subscription["upgrade_available_quality"] = ""
        subscription["last_upgraded"] = time.time()
        initial_download = subscription.pop("pending_initial_download", False)
        if initial_download:
            subscription["first_downloaded_at"] = subscription["last_upgraded"]
        subscription.pop("acquisition_status", None)
        old_media_path = str(subscription.get("existing_path") or "")
        changed = True
        _persist_movie_subscriptions_background()

    if initial_download:
        broadcast({"type": "movie_subscriptions_update", **movie_subscriptions_payload()})
        return

    # DownloadJob hat die neue Datei bereits atomar committed. Bei abweichender
    # Container-Endung bleibt die alte Datei daneben liegen; nur dann bereinigen.
    try:
        candidates = [
            path for path in out_path.parent.glob(out_path.stem + ".*")
            if path.suffix.casefold() in {".mp4", ".mkv", ".webm", ".avi", ".mov", ".m4v"}
            and path.is_file()
        ]
        valid_candidates = [
            path for path in candidates if validate_media_file(path)[0]
        ]
        if valid_candidates:
            newest = max(valid_candidates, key=lambda path: path.stat().st_mtime_ns)
            old_path = Path(old_media_path)
            if old_path.is_absolute():
                root = Path(state.save_path).expanduser().resolve(strict=False)
                resolved_old = old_path.expanduser().resolve(strict=False)
                try:
                    resolved_old.relative_to(root)
                    old_is_safe = True
                except ValueError:
                    old_is_safe = False
                if old_is_safe and resolved_old != newest.resolve(strict=False):
                    resolved_old.unlink(missing_ok=True)
                    log(f"Qualitäts-Upgrade: alte Filmdatei gelöscht: {resolved_old.name}")
            for candidate in candidates:
                if candidate != newest:
                    candidate.unlink(missing_ok=True)
                    log(f"Qualitäts-Upgrade: alte Filmdatei gelöscht: {candidate.name}")
    except OSError as exc:
        log(f"Qualitäts-Upgrade: alte Filmdatei konnte nicht bereinigt werden: {exc}", "warn")
    if changed:
        broadcast({"type": "movie_subscriptions_update", **movie_subscriptions_payload()})


def _movie_subscription_download_failed(movie_slug: str, message: str) -> None:
    changed = False
    with state.movie_subscriptions_lock:
        for entry in state.movie_subscriptions:
            if entry.get("pending_slug") != movie_slug:
                continue
            entry["pending_slug"] = ""
            entry.pop("pending_initial_download", None)
            entry["last_error"] = "" if message == "Abgebrochen" else str(message)[:240]
            entry["last_checked"] = time.time()
            changed = True
        if changed:
            _persist_movie_subscriptions_background()
    if changed:
        broadcast({"type": "movie_subscriptions_update", **movie_subscriptions_payload()})


def _existing_valid_episode_path(series_title: str, season: int, episode: int) -> Optional[Path]:
    expected = series_episode_out_path(series_title, season, episode)
    if not expected.parent.exists():
        return None
    video_suffixes = {".mp4", ".mkv", ".webm", ".avi", ".mov", ".m4v"}
    for candidate in expected.parent.glob(expected.stem + ".*"):
        if candidate.suffix.casefold() not in video_suffixes:
            continue
        valid, detail = _valid_media_cached(candidate)
        if valid:
            return candidate
        log(f"  Vorhandene Episode ist ungültig und wird ersetzt: {candidate.name} ({detail})", "warn")
    return None


def _episode_jellyfin_identity(
    base_slug: str,
    series_title: str,
    jf_client: JellyfinClient,
    jf_series: Optional[List[dict]],
) -> tuple[tuple[str, ...], set[str], str]:
    """Ermittelt eine eindeutige Serienidentität; Mehrdeutigkeit blockiert."""
    with state.watchlist_lock:
        stored = watchlist_lookup(base_slug)
        entry = dict(stored) if stored else {}
    tmdb_id = str(entry.get("tmdb_id") or "")
    aliases = list(dict.fromkeys(filter(None, (
        series_title,
        entry.get("title", ""),
        *(entry.get("aliases") or []),
    ))))
    tmdb = get_tmdb_series(series_title, tmdb_id)
    if tmdb:
        tmdb_id = str(tmdb_id or tmdb.get("tmdb_id") or "")
        aliases = list(dict.fromkeys(filter(None, (
            *aliases,
            tmdb.get("title", ""),
            tmdb.get("original_title", ""),
        ))))
    series_ids = jf_client.series_ids_for(
        series_title, tmdb_id=tmdb_id, aliases=aliases, items=jf_series,
    )
    if series_ids is None:
        raise RuntimeError("Jellyfin-Zuordnung mehrdeutig")
    return tuple(aliases), series_ids, tmdb_id


def _is_jellyfin_safety_block(reason: str) -> bool:
    return str(reason or "").startswith("Jellyfin")


def _content_already_available(movie: FilmpalastMovie, slug: str) -> tuple[bool, str]:
    """Serverseitiger Duplikatschutz für manuelle und automatische Queue-Adds."""
    episode_info = parse_episode_slug(slug)
    jf_client = get_jellyfin_client()
    if episode_info:
        series_title = strip_episode_suffix(movie.title) or movie.title
        if _existing_valid_episode_path(series_title, episode_info[1], episode_info[2]):
            return True, "lokal vorhanden"
        if jf_client.configured:
            jf_series = get_jellyfin_series()
            with state.jellyfin_cache_lock:
                config_generation = state.jellyfin_config_generation
                data_generation = state.jellyfin_episode_data_generation
                series_available = state.jellyfin_series_available
            if jf_series is None or not series_available:
                return True, "Jellyfin-Serienindex nicht verfügbar"
            try:
                aliases, series_ids, _tmdb_id = _episode_jellyfin_identity(
                    episode_info[0], series_title, jf_client, jf_series,
                )
            except RuntimeError as exc:
                return True, str(exc)
            items, live_available, _stale, _checked_at = get_jellyfin_targeted_episodes(
                series_ids,
            )
            if items is None or not live_available:
                return True, "Jellyfin nicht erreichbar"
            with state.jellyfin_cache_lock:
                if (
                    config_generation != state.jellyfin_config_generation
                    or data_generation != state.jellyfin_episode_data_generation
                ):
                    return True, "Jellyfin-Daten werden gerade aktualisiert"
            if jf_client.has_episode(
                series_title, episode_info[1], episode_info[2], items=items,
                aliases=aliases, series_ids=series_ids,
            ):
                return True, "in Jellyfin vorhanden"
            if series_ids and uses_index(jf_client):
                items, confirmed, _, _ = confirm_jellyfin_episode_membership(series_ids)
                if items is None or not confirmed:
                    return True, "Jellyfin nicht erreichbar"
                with state.jellyfin_cache_lock:
                    if (config_generation != state.jellyfin_config_generation
                            or data_generation != state.jellyfin_episode_data_generation):
                        return True, "Jellyfin-Daten werden gerade aktualisiert"
                if jf_client.has_episode(
                    series_title, episode_info[1], episode_info[2], items=items,
                    aliases=aliases, series_ids=series_ids,
                ):
                    return True, "in Jellyfin vorhanden"
        return False, ""

    if _existing_valid_movie_path(Path(state.save_path), movie) is not None:
        return True, "lokal vorhanden"
    if jf_client.configured:
        items = get_jellyfin_library()
        with state.jellyfin_cache_lock:
            config_generation = state.jellyfin_config_generation
            data_generation = state.jellyfin_movie_data_generation
            library_available = state.jellyfin_library_available
        if items is None or not library_available:
            return True, "Jellyfin nicht erreichbar"
        title = clean_movie_title(movie.title)
        tmdb = get_tmdb_client().movie_summary(title, movie.year)
        with state.jellyfin_cache_lock:
            if (
                config_generation != state.jellyfin_config_generation
                or data_generation != state.jellyfin_movie_data_generation
            ):
                return True, "Jellyfin-Daten werden gerade aktualisiert"
        if jf_client.match(
            title, movie.year, items=items, tmdb_id=(tmdb or {}).get("tmdb_id", ""),
        ):
            return True, "in Jellyfin vorhanden"
    return False, ""


def _episode_candidates(movie, slug, episode, known, refresh, cancelled, gate_seen, *, fallback_only=False):
    """Resolve providers one at a time, including after a failed transfer."""
    from features.episode_source_probe import episode_source_providers

    original_provider = provider_for_value(slug)
    providers = list(episode_source_providers(provider_priority("series"), provider_priority("anime")))
    # Keep the explicitly selected source usable, including anime-only catalogs.
    if original_provider not in providers:
        providers.append(original_provider)
    order = {provider: index for index, provider in enumerate(provider_order("series"))}
    preferred = _movie_provider(movie, slug) if getattr(movie, "_subscription_new_source", False) else ""
    # SerienStream ist die erste Wahl, solange keine Sperre erkannt wurde.
    # Während einer Sperre (Cooldown/Probe) wird es unten übersprungen; nach
    # abgelaufenem Cooldown bleibt es bis zur erfolgreichen Probe die letzte
    # Reserve. So laufen die übrigen Anbieter sofort und ohne Wartezeit.
    serienstream_first = (
        not fallback_only and state.provider_health.request_allowed("serienstream")
    )

    def _serienstream_rank(provider):
        if provider != "serienstream":
            return 1
        return 0 if serienstream_first else 2

    providers.sort(key=lambda provider: (
        provider != preferred, _serienstream_rank(provider), order.get(provider, len(order)),
    ))
    known = [movie, *known]
    title = strip_episode_suffix(movie.title) or movie.title
    required_language = _queue_requested_language(slug)
    aliases = None
    seen = set()
    for provider in providers:
        if (cancelled and cancelled()) or not _queue_slug_claimed(slug):
            return
        if (required_language and provider in PROVIDER_CATALOG
                and not provider_supports_languages(provider, (required_language,))
                and selected_episode_language(provider, slug) != required_language):
            continue
        if provider == "serienstream" and (fallback_only or not state.provider_health.routing_allowed(provider)):
            gate_seen[0] = gate_seen[0] or original_provider == provider
            continue
        candidates = [candidate for candidate in known if candidate.hosters
                      and _movie_provider(candidate, slug) == provider
                      and not (provider == original_provider and refresh)]
        if not candidates:
            if provider == original_provider:
                try:
                    fresh = load_movie_for_slug(slug)
                except ProviderBlockedError as exc:
                    if provider == "serienstream":
                        _mark_serienstream_blocked(exc.reason, str(exc))
                        gate_seen[0] = True
                    fresh = None
                except Exception as exc:  # noqa: BLE001 - isolate provider errors
                    log(f"  Episodenseite noch nicht ladbar: {exc}", "warn")
                    if provider == "serienstream":
                        _mark_serienstream_blocked("provider_error", str(exc))
                        gate_seen[0] = True
                    fresh = None
                if fresh and fresh.hosters:
                    state.fp_movies[slug] = fresh
                    candidates = [fresh]
            else:
                if aliases is None:
                    aliases = _episode_fallback_aliases(slug, title)
                candidates = find_episode_fallbacks(
                    title, episode[1], episode[2], aliases=aliases, source_slug=slug,
                    excluded_providers=set(PROVIDER_CATALOG) - {provider}, limit=1,
                )
        for candidate in candidates:
            if candidate.url not in seen:
                seen.add(candidate.url)
                yield candidate


def _film_candidates(sources, slug, fallbacks_loaded):
    yield from sources
    if not fallbacks_loaded[0]:
        fallbacks_loaded[0] = True
        alternatives = find_movie_source_fallbacks(sources[0], slug, {candidate.url for candidate in sources})
        sources.extend(alternatives)
        yield from alternatives


def run_download_queue(
    jobs: List[tuple],
    out_root: Path,
    movie_fallbacks: Optional[Dict[str, List[FilmpalastMovie]]] = None,
    start_queue: bool = True,
    cancelled: Optional[Callable[[], bool]] = None,
    *,
    fallback_only: bool = False,
):
    """jobs: Liste von (movie, slug)-Paaren. Der slug ist der Queue-Schlüssel
    (z.B. 'serienstream:the-last-of-us-s01e01') – daraus wird die Serie/Staffel/
    Episode erkannt. Wichtig: NICHT aus movie.url ableiten, denn bei s.to/moflix
    ist das letzte URL-Segment 'episode-1'/'1' und würde die Serie fälschlich als
    Film in den Wurzelordner legen.

    SerienStream-Episoden werden erst hier unmittelbar vor der Verarbeitung
    geladen. Provider-Sperren lassen ihren logischen Queue-Claim offen."""
    out_root.mkdir(parents=True, exist_ok=True)
    unsupported_domains: set = set()
    gated_jobs: List[tuple] = []
    queued_slugs: set = set()

    for movie, movie_slug in jobs:
        if (cancelled and cancelled()) or not _queue_slug_claimed(movie_slug):
            continue
        log(f"─── {movie.title} ───")

        # Bereits vorhandene Episode NICHT erneut auflösen/laden. Spart /r?t=-
        # Requests (wichtig fürs Gate) und macht das erneute Anstoßen nach einem
        # Captcha-Cooldown praktikabel: nur die noch fehlenden Folgen werden
        # verarbeitet statt der ganzen Staffel.
        ep_info = parse_episode_slug(movie_slug)
        if ep_info:
            # Originalen Serientitel EIN EINZIGES MAL festhalten (vor einem
            # etwaigen Hoster-Refresh oder Fallback), damit der "schon
            # vorhanden?"-Check und der tatsächliche Zielordner garantiert
            # denselben Serien-/Staffel-Ordner verwenden. Würde man den Titel
            # später aus einem inzwischen ersetzten movie-Objekt neu ableiten,
            # könnte eine leicht abweichende Anbieter-Formatierung die Episode
            # in einem zweiten, abweichenden Ordner landen lassen.
            orig_series_title = strip_episode_suffix(movie.title) or movie.title
            existing_file = _existing_valid_episode_path(orig_series_title, ep_info[1], ep_info[2])
            if existing_file is not None:
                if not (cancelled and cancelled()) and _queue_slug_claimed(movie_slug):
                    on_job_done(True, "bereits vorhanden", movie.title, existing_file, slug=movie_slug)
                continue

        else:
            existing_movie = (
                None
                if bool(getattr(movie, "_allow_quality_upgrade", False))
                else _existing_valid_movie_path(out_root, movie)
            )
            if existing_movie is not None:
                if not (cancelled and cancelled()) and _queue_slug_claimed(movie_slug):
                    on_job_done(True, "bereits vorhanden", movie.title, existing_movie, slug=movie_slug)
                continue

        original_movie = movie
        required_language = _queue_requested_language(movie_slug)
        known = (movie_fallbacks or {}).get(movie_slug, [])
        barren_hoster_urls: set = set()
        gate_seen = [False]
        episode_candidates = None
        if ep_info:
            language_job = _queue_job_for_slug(movie_slug) or {}
            refresh = (
                language_job.get("wait_reason") == "language_unavailable"
                or (language_job.get("wait_reason") == "source_unavailable"
                    and language_job.get("content_language")
                    and not language_job.get("language_checked_at"))
            )
            episode_candidates = _episode_candidates(
                movie, movie_slug, ep_info, known, refresh, cancelled, gate_seen,
                fallback_only=fallback_only,
            )
            source_movies = []
            source_fallbacks_loaded = [True]
            candidates = episode_candidates
        else:
            source_by_url = {}
            for candidate in [movie, *known]:
                source_by_url.setdefault(candidate.url, candidate)
            source_movies = list(source_by_url.values())
            source_fallbacks_loaded = [movie_fallbacks is not None and movie_slug in movie_fallbacks]
            candidates = _film_candidates(source_movies, movie_slug, source_fallbacks_loaded)

        result = _HosterResult()
        source_index = 0
        for source_index, candidate in enumerate(candidates):
            if ep_info:
                source_movies.append(candidate)
            if required_language:
                candidate._required_content_language = required_language
            with state.hoster_extract_lock:
                result = _extract_from_movie(
                    candidate, unsupported_domains, barren_hoster_urls=barren_hoster_urls,
                )
            gate_seen[0] = gate_seen[0] or bool(result.gated)
            if result.stream_info:
                movie = candidate
                break

        if required_language:
            _update_queue_job(movie_slug, persist=False, language_checked_at=time.time())

        if not result.stream_info:
            if ep_info and gate_seen[0] and provider_for_value(movie_slug) == "serienstream":
                # s.to-Gate aktiv UND kein Fallback nutzbar – bis zur nächsten
                # Provider-Probe zurückstellen (NICHT als erledigt zählen).
                gated_jobs.append((original_movie, movie_slug, source_movies))
                log("  Zurückgestellt – serienstream Captcha-Gate aktiv (Fallback erfolglos)", "warn")
            elif ep_info and not (cancelled and cancelled()) and _queue_slug_claimed(movie_slug):
                # Eine heute nicht extrahierbare Episode ist nicht automatisch
                # dauerhaft verloren. Der logische Job bleibt offen und wird mit
                # begrenztem Backoff erneut über alle Quellen geprüft.
                if _defer_provider_episode(
                    original_movie,
                    movie_slug,
                    out_root,
                    movie_fallbacks,
                    reason=(
                        "language_unavailable"
                        if required_language and source_movies and all(
                            _source_languages(source)
                            and required_language not in _source_languages(source)
                            for source in source_movies
                        ) else "source_unavailable"
                    ),
                    sources=source_movies,
                ):
                    queued_slugs.add(movie_slug)
                elif _queue_slug_claimed(movie_slug):
                    on_job_done(
                        False,
                        "Quellen-Wiederholung konnte nicht vorgemerkt werden",
                        movie.title,
                        Path(""),
                        slug=movie_slug,
                    )
            else:
                if not (cancelled and cancelled()) and _queue_slug_claimed(movie_slug):
                    on_job_done(False, "kein Hoster extrahierbar", movie.title, Path(""), slug=movie_slug)
            continue

        # Episode vs. Film aus dem Queue-Slug erkennen (NICHT aus movie.url –
        # s.to/moflix haben dort 'episode-1'/'1' als letztes Segment).
        episode_info = parse_episode_slug(movie_slug)
        if episode_info:
            _base_slug, season, episode = episode_info
            out_path = series_episode_out_path(orig_series_title, season, episode)
        else:
            primary_movie = source_movies[0]
            out_path = out_root / build_movie_filename(
                clean_movie_title(primary_movie.title), primary_movie.year,
            )

        enqueued = _enqueue_hoster_attempt(
            movie=movie,
            movie_slug=movie_slug,
            out_path=out_path,
            result=result,
            unsupported_domains=unsupported_domains,
            failed_hoster_urls=set(),
            attempt_errors=[],
            source_movies=source_movies,
            source_index=source_index,
            source_fallbacks_loaded=source_fallbacks_loaded,
            refreshed_hoster_urls=set(),
            barren_hoster_urls=barren_hoster_urls,
            cancelled=cancelled,
            gate_seen=gate_seen,
            episode_candidates=episode_candidates,
            gate_retry=lambda reason="provider_gate", primary=original_movie, slug=movie_slug, sources=source_movies: _defer_provider_episode(
                primary, slug, out_root, movie_fallbacks, reason=reason, sources=sources,
            ),
        )
        if enqueued:
            queued_slugs.add(movie_slug)

    # Am Captcha-Gate hängengebliebene Episoden zentral sammeln. Das gilt auch
    # für einen einzelnen Vorbereitungsjob ohne Erfolg.
    if gated_jobs:
        deferred = 0
        for gated_movie, gated_slug, gated_sources in gated_jobs:
            if (cancelled and cancelled()) or not _queue_slug_claimed(gated_slug):
                continue
            if _defer_provider_episode(
                gated_movie, gated_slug, out_root, movie_fallbacks,
                sources=gated_sources,
            ):
                deferred += 1
                queued_slugs.add(gated_slug)
                continue
            # Ein zurückgestellter Provider-Job ist nie ein terminaler Fehler.
        if deferred:
            log(
                f"⏳ {deferred} Episode(n) warten auf die nächste einzelne "
                f"SerienStream-Probe."
            )

    # Erst nach der Gate-Entscheidung starten. on_queue_done sieht dadurch
    # entweder den wartenden Provider-Job oder einen terminalen Versuch.
    if start_queue:
        log("─── Starte Queue (max. 2 parallel) ───")
        state.dl_queue.start()

    # Telegram benötigt die konkreten Slugs, um bei Mehrfachanfragen sofort zu
    # erkennen, welche Episoden tatsächlich gestartet/zurückgestellt wurden.
    return queued_slugs


_SERVICE_EXPORTS = (
    "_existing_valid_movie_path",
    "_movie_subscription_download_finished",
    "_movie_subscription_download_failed",
    "_existing_valid_episode_path",
    "_episode_jellyfin_identity",
    "_is_jellyfin_safety_block",
    "_content_already_available",
    "run_download_queue",
)
publish_service(globals(), _SERVICE_EXPORTS)
