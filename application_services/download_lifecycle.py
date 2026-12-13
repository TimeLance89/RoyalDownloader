"""Download completion, provider health, and fallback lifecycle services."""
# Runtime service publication is intentionally invisible to static name resolution.
# ruff: noqa: F821

import math

from core.queue_jobs import (
    SOURCE_RETRY_BASE_SECONDS, SOURCE_RETRY_MAX_SECONDS, SOURCE_RETRY_BUDGET_SECONDS,
    SOURCE_RETRY_MIN_ATTEMPTS, source_retry_after_failure,
)
from integrations.jellyfin_reads import background_inventory_reads
from application_services.runtime import (
    backend_value,
    import_backend_namespace,
    publish_service,
)
from application_services.watchlist_profiles import owns_watchlist_entry
from features.monster_series_extension import (
    monster_source_episode_slug,
    parse_monster_virtual_episode,
)
from features.episode_source_probe import episode_source_fingerprints, episode_source_providers, huhu_series_tmdb_id
from features.subscription_languages import subscription_content_languages
from media.downloader import DownloadJob
from providers.aniworld import aniworld_episode_slug
from providers.tmdb_embeds import tmdb_embed_series_id
from application_services.media_scans import request_media_scan, media_scan_manager

globals().update(import_backend_namespace())


# ---------------------------------------------------------------------------
# Download-Pipeline (1:1 aus main.py._build_and_start_queue portiert)
# ---------------------------------------------------------------------------
def on_job_progress(
    pct: float,
    msg: str,
    label: str,
    *,
    slug: str = "",
    job_id: str = "",
    attempt_id: str = "",
    downloaded_bytes: int = 0,
    total_bytes=None,
    speed_bps: float = 0.0,
    eta_seconds=None,
):
    payload = {"type": "progress", "label": label, "msg": msg}
    if slug:
        current = _queue_job_for_slug(slug)
        if not current or (
            job_id and current.get("job_id") != job_id
        ) or (
            attempt_id and current.get("attempt_id") != attempt_id
        ) or current.get("status") == "cancelling":
            return False
        if pct < 0 and current.get("status") == "waiting_provider":
            return False
        now = time.monotonic()
        with state.queue_claim_lock:
            last_persisted = float(state.queue_job_persist_times.get(slug) or 0)
            should_persist = pct >= 100 or now - last_persisted >= 1.0
            if should_persist:
                state.queue_job_persist_times[slug] = now
        logical = _update_queue_job(
            slug,
            persist=False,
            expected_job_id=job_id,
            expected_attempt_id=attempt_id,
            status="downloading",
            progress=max(0.0, pct) if pct >= 0 else None,
            downloaded_bytes=max(0, int(downloaded_bytes or 0)),
            total_bytes=total_bytes,
            speed_bps=max(0.0, float(speed_bps or 0)),
            eta_seconds=eta_seconds,
        )
        if should_persist:
            _persist_queue_state()
        if logical:
            payload["job"] = logical
            job_id = logical["job_id"]
    if job_id:
        payload["job_id"] = job_id
    if attempt_id:
        payload["attempt_id"] = attempt_id
    if slug:
        payload["slug"] = slug
    if pct >= 0:
        payload["pct"] = pct
    broadcast(payload)
    return True


def _failure_record(previous, message: str) -> dict:
    attempts = int(previous.get("attempts", 0)) if isinstance(previous, dict) else 0
    attempts += 1
    retry_delay = min(6 * 60 * 60, 5 * 60 * (2 ** min(attempts - 1, 6)))
    return {
        "message": str(message)[:240],
        "attempts": attempts,
        "next_retry": time.time() + retry_delay,
    }


def _record_watchlist_download_notification(entry: dict, slug: str, *, audio_check_status="") -> bool:
    from features.subscription_receipts import record_download_receipt

    return record_download_receipt(entry, slug, time.time(), audio_check_status)


def _watchlist_retry_allowed(slug: str) -> bool:
    with state.watchlist_lock:
        for entry in state.watchlist:
            failure = (entry.get("failed_downloads") or {}).get(slug)
            if isinstance(failure, dict):
                if failure.get("audio_language_mismatch"):
                    return False
                return time.time() >= float(failure.get("next_retry", 0) or 0)
    return True


def _ensure_jellyfin_media_readable(path: Path) -> None:
    """Repariert auch bereits vorhandene Dateien aus älteren Downloads."""
    media_path = Path(path)
    try:
        if media_path.is_file():
            DownloadJob._make_published_media_readable(media_path)
    except OSError:
        pass


def on_job_done(
    ok: bool,
    msg: str,
    label: str,
    out_path: Path,
    hoster_url: str = "",
    slug: str = "",
    job_id: str = "",
    attempt_id: str = "",
):
    # Der Counter-Eintrag ist das einmalige Abschlusstoken. Entfernen/Abbruch
    # kann es vor einem verspäteten Callback konsumieren; dieser wird dann
    # vollständig ignoriert und kann done/total nicht mehr verfälschen.
    with state.queue_claim_lock:
        current = _queue_job_for_slug(slug) if slug else None
        if slug and (
            current is None
            or (job_id and current.get("job_id") != job_id)
            or (attempt_id and current.get("attempt_id") != attempt_id)
        ):
            return False
        if current and current.get("status") == "cancelling":
            ok, msg = False, "Abgebrochen"
        with state.download_state_lock:
            if slug and slug not in state.counted_queue_slugs:
                return False
            if slug:
                state.provider_waiting_jobs.pop(slug, None)
            if ok and slug:
                state.done_slugs.add(slug)
            state.done_jobs += 1
            if slug:
                state.counted_queue_slugs.discard(slug)
                state.picked.discard(slug)
            done_jobs = state.done_jobs
            total_jobs = state.total_jobs
            successful_jobs = len(state.done_slugs)
            failed_jobs = max(0, done_jobs - successful_jobs)
        exhausted = not ok and current and current.get("wait_reason") == "source_exhausted" and msg != "Abgebrochen"
        exhausted_subscription = False
        if exhausted:
            parsed = parse_episode_slug(slug)
            with state.watchlist_lock:
                for entry in state.watchlist:
                    if slug in entry.get("known_slugs", ()) or (parsed and parsed[0] == entry.get("base_slug")):
                        exhausted_subscription = True
                        records = entry.setdefault("exhausted_source_retries", {})
                        previous = (records.get(slug) or {}).get("fingerprints") or []
                        observed = current.get("source_retry_fingerprints") or []
                        records[slug] = {
                            "fingerprints": sorted(set(previous) | set(observed))[:256],
                            "next_check": time.time() + SOURCE_RETRY_MAX_SECONDS,
                        }
    if exhausted_subscription:
        _persist_watchlist_background()
    if hoster_url:
        state.hoster_intel.record_download(hoster_url, ok)
    if ok:
        log(f"Fertig: {label} -> {out_path}")
        _ensure_jellyfin_media_readable(out_path)
        # Nicht auf eine vollständig leere Queue warten: Dauerhafte
        # Seerr-/Abo-Queues können sonst fertige Dateien minutenlang vor
        # Jellyfin verbergen. Der persistente Scan-Manager bündelt die finalen
        # Dateien, ohne hier Netzwerkzugriffe oder ffprobe auszuführen.
        request_media_scan("download", out_path, slug=slug)
    else:
        log(f"Fehler {label}: {msg}", "err")
    terminal_job = None
    if slug:
        # `picked` bildet ausschließlich noch offene Warteschlangen-Einträge ab.
        # Erst hier entfernen: Laufzeit-Fallbacks erreichen diese Funktion erst
        # nach Erfolg oder nachdem wirklich alle Anbieter ausgeschöpft sind.
        terminal_job = _terminal_queue_job(
            slug,
            "completed" if ok else ("cancelled" if msg == "Abgebrochen" else "failed"),
            error="" if ok else msg,
            final_path=str(out_path) if ok else "",
            persist=False,
            expected_job_id=job_id,
            expected_attempt_id=attempt_id,
        )
        _persist_queue_state()
        if exhausted and terminal_job:
            store = getattr(state, "personal_requests", None)
            if store is not None and hasattr(store, "mark_source_retry_classified"):
                store.mark_source_retry_classified([terminal_job["job_id"]])
        watchlist_changed = False
        parsed_episode = parse_episode_slug(slug)
        with state.watchlist_lock:
            for entry in state.watchlist:
                base_slug = entry.get("base_slug", "")
                pending = state.watchlist_new_slugs.get(base_slug, set())
                failures = entry.get("failed_downloads")
                failures = failures if isinstance(failures, dict) else {}
                # A concurrent subscription check may already have removed
                # the finished episode from pending after finding its file.
                # Manual downloads and retries also belong to the subscription.
                belongs_to_subscription = bool(
                    parsed_episode and parsed_episode[1] > 0 and (
                        parsed_episode[0] == base_slug
                        or slug in (entry.get("known_slugs") or [])
                    )
                )
                if slug not in pending and slug not in failures and not (ok and belongs_to_subscription):
                    continue
                entry["failed_downloads"] = failures
                if ok:
                    pending.discard(slug)
                    failures.pop(slug, None)
                    (entry.get("exhausted_source_retries") or {}).pop(slug, None)
                    if owns_watchlist_entry(entry, (terminal_job or {}).get("requested_by_user_id") or None):
                        _record_watchlist_download_notification(
                            entry, slug, audio_check_status=(terminal_job or {}).get("audio_check_status", ""),
                        )
                    if not pending:
                        state.watchlist_new_slugs.pop(base_slug, None)
                elif msg != "Abgebrochen":
                    failures[slug] = _failure_record(failures.get(slug), msg)
                    if (terminal_job or {}).get("audio_check_status") == "mismatch":
                        failures[slug]["audio_language_mismatch"] = True
                        entry.setdefault("episode_states", {})[slug] = "waiting_for_language"
                        waiting = set(entry.get("waiting_language_slugs") or [])
                        waiting.add(slug)
                        entry["waiting_language_slugs"] = sorted(waiting)
                        (entry.get("episode_language_checks") or {}).pop(slug, None)
                        pending.discard(slug)
                else:
                    failures.pop(slug, None)
                watchlist_changed = True
            if watchlist_changed:
                _persist_watchlist_background()
        if watchlist_changed:
            broadcast({"type": "watchlist_update", **watchlist_payload()})
        if not ok and not parse_episode_slug(slug):
            _movie_subscription_download_failed(slug, msg)
        with state.telegram_jobs_lock:
            telegram_job = state.telegram_jobs.pop(slug, None)
        if telegram_job:
            if telegram_job.get("kind") == "series":
                _telegram_series_job_result(telegram_job, slug, ok, msg, out_path)
            else:
                threading.Thread(
                    target=_telegram_finish_job,
                    args=(telegram_job, ok, msg, out_path),
                    daemon=True,
                ).start()
        with state.seerr_jobs_lock:
            seerr_jobs = state.seerr_jobs.pop(slug, [])
        for seerr_job in seerr_jobs:
            _seerr_job_result(seerr_job, slug, ok, msg, out_path)
    broadcast({
        "type": "job_done", "ok": ok, "label": label, "slug": slug, "msg": msg,
        "job_id": (terminal_job or {}).get("job_id", ""),
        "attempt_id": (terminal_job or {}).get("attempt_id", attempt_id),
        "job": terminal_job,
        "done_jobs": done_jobs, "total_jobs": total_jobs,
        "successful_jobs": successful_jobs, "failed_jobs": failed_jobs,
        "active": state.dl_queue.active_count(), "pending": state.dl_queue.pending_count(),
    })
    return True


def _refresh_jellyfin_after_download_once():
    """Scan anstoßen und den UI-Cache während des Jellyfin-Imports erneuern."""
    if not state.jellyfin_refresh_lock.acquire(blocking=False):
        log("Jellyfin-Aktualisierung läuft bereits.")
        return
    try:
        with state.jellyfin_cache_lock:
            jf_client = get_jellyfin_client()
            generation = state.jellyfin_config_generation
            user_id = state.jellyfin_cfg.get("user_id", "").strip()
        if not jf_client.configured:
            return
        # Read-only reconciliation: scan initiation belongs exclusively to the
        # durable coordinator, including queue-cancellation compatibility calls.
        log("Medienbestand nach gebündelter Aktualisierung abgleichen.")
        started = time.monotonic()
        for deadline in (5, 15, 30, 60, 120):
            if media_scan_manager().stop_event.wait(max(0.0, deadline - (time.monotonic() - started))):
                return
            withdrawn_slugs: set[str] = set()
            with state.jellyfin_cache_lock:
                if generation != state.jellyfin_config_generation:
                    log("Jellyfin-Aktualisierung verworfen: Konfiguration wurde geändert.", "warn")
                    return

            with background_inventory_reads():
                # Rich movie snapshots also publish the identical badge index.
                # Keep every reconciliation deadline and separate user data.
                get_jellyfin_library(force=True)
                get_jellyfin_episodes(force=True)
                get_jellyfin_series(force=True)
                if user_id:
                    get_jellyfin_user_episodes(force=True)
            with state.jellyfin_cache_lock:
                # Ein Bibliotheksscan kann die Episoden jeder einzelnen Serie
                # verändert haben. Detail-Caches werden deshalb atomar
                # verworfen und beim nächsten Öffnen gezielt neu aufgebaut.
                state.jellyfin_targeted_episodes.clear()
                if generation != state.jellyfin_config_generation:
                    log("Jellyfin-Aktualisierung verworfen: Konfiguration wurde geändert.", "warn")
                    return
                global_episodes = state.jellyfin_episodes
                global_series = state.jellyfin_series
                global_available = state.jellyfin_episodes_available
                global_series_available = state.jellyfin_series_available
                user_episodes = state.jellyfin_user_episodes if user_id else None
                user_available = state.jellyfin_user_episodes_available if user_id else False
                data_generation = state.jellyfin_episode_data_generation

            # NAS-Scan/Policy außerhalb des Watchlist-Locks berechnen. Sonst
            # blockieren Bell, Abo-Aktionen und fertige Download-Callbacks.
            with state.watchlist_lock:
                snapshots = []
                for entry in state.watchlist:
                    entry["check_generation"] = int(entry.get("check_generation", 0)) + 1
                    entry["check_in_progress"] = True
                    snapshots.append((
                        entry,
                        dict(entry),
                        state.series_cache.get(entry["base_slug"]),
                        entry["check_generation"],
                    ))
            calculated_updates = []
            global_error = ""
            if global_episodes is None or not global_available:
                global_error = "Jellyfin nicht erreichbar – Auto-Download pausiert"
            elif global_series is None or not global_series_available:
                global_error = "Jellyfin-Serienindex nicht verfügbar"
            with state.watchlist_lock:
                state.watchlist_global_error = global_error
            for entry, snapshot, series, revision in snapshots:
                needs_user = normalize_watch_mode(snapshot.get("download_mode")) == WATCH_MODE_NEXT_SEASON
                if global_error:
                    calculated_updates.append((entry, revision, None, ""))
                elif needs_user and (not user_id or user_episodes is None or not user_available):
                    calculated_updates.append((entry, revision, None, "Jellyfin-Benutzerstatus nicht verfügbar"))
                elif series is not None:
                    try:
                        calculated = _calculate_watchlist_entry_state(
                            snapshot, series, jf_client, global_episodes, user_episodes,
                            global_series,
                        )
                        calculated_updates.append((entry, revision, calculated, ""))
                    except Exception as exc:
                        calculated_updates.append((entry, revision, None, str(exc)[:240]))
                else:
                    calculated_updates.append((entry, revision, None, ""))
            with state.jellyfin_cache_lock:
                data_is_current = (
                    generation == state.jellyfin_config_generation
                    and data_generation == state.jellyfin_episode_data_generation
                )
                with state.watchlist_lock:
                    if data_is_current:
                        for entry, revision, calculated, error in calculated_updates:
                            if not any(current is entry for current in state.watchlist):
                                continue
                            if int(entry.get("check_generation", 0)) != revision:
                                continue
                            if error:
                                entry["last_checked"] = time.time()
                                entry["last_error"] = error
                            elif calculated is not None:
                                withdrawn_slugs.update(
                                    _apply_watchlist_entry_state(entry, calculated)
                                )
                            entry["check_in_progress"] = False
                    else:
                        for entry, _snapshot, _series, revision in snapshots:
                            if (
                                any(current is entry for current in state.watchlist)
                                and int(entry.get("check_generation", 0)) == revision
                            ):
                                entry["check_in_progress"] = False
                    _persist_watchlist_background()
            if withdrawn_slugs:
                _cancel_withdrawn_watchlist_slugs(
                    withdrawn_slugs,
                    "In Jellyfin vorhanden oder nicht mehr Teil der Abo-Regel",
                )
            broadcast({"type": "jellyfin_update", **watchlist_payload()})
    finally:
        state.jellyfin_refresh_lock.release()


def refresh_jellyfin_after_download():
    """Fasst parallele Scan-Anforderungen zusammen, ohne eine zu verlieren."""
    with state.jellyfin_refresh_request_lock:
        state.jellyfin_refresh_pending = True
        if state.jellyfin_refresh_running:
            log("Jellyfin-Aktualisierung wurde vorgemerkt.")
            return
        state.jellyfin_refresh_running = True
    try:
        while True:
            with state.jellyfin_refresh_request_lock:
                state.jellyfin_refresh_pending = False
            _refresh_jellyfin_after_download_once()
            with state.jellyfin_refresh_request_lock:
                if state.jellyfin_refresh_pending:
                    continue
                state.jellyfin_refresh_running = False
                return
    except Exception:
        with state.jellyfin_refresh_request_lock:
            state.jellyfin_refresh_running = False
        raise


def on_queue_done():
    with state.queue_lifecycle_lock:
        _on_queue_done_locked()


def _reconcile_idle_queue_state_locked() -> int:
    """Beendet verwaiste Zaehltoken und entfernt alte Gate-Sperrmarker."""
    if (
        state.dl_queue.active_count()
        or state.dl_queue.pending_count()
        or state.queue_prepare_lock.locked()
    ):
        return 0

    with state.queue_claim_lock:
        with state.download_state_lock:
            counted = set(state.counted_queue_slugs)
        claimed = set(state.picked)
        valid_retries = set(state.provider_waiting_jobs) & counted & claimed
        for slug in set(state.provider_waiting_jobs) - valid_retries:
            state.provider_waiting_jobs.pop(slug, None)
        orphaned = counted - valid_retries
        restart_retry_worker = bool(valid_retries) and not state.provider_retry_worker_running

    if restart_retry_worker:
        _ensure_provider_retry_worker()

    for slug in sorted(orphaned):
        movie = state.fp_movies.get(slug)
        label = movie.title if movie is not None else slug
        on_job_done(
            False,
            "Downloadvorbereitung ohne Abschluss beendet",
            label,
            Path(""),
            slug=slug,
        )
    return len(orphaned)


def _on_queue_done_locked():
    # Ein alter Scheduler kann auslaufen, während bereits ein neuer
    # Vorbereitungsjob eingereiht wurde. Dann gehört dieses Done-Ereignis noch
    # nicht zum tatsächlichen Ende der gemeinsamen Auto-Queue.
    if state.dl_queue.active_count() or state.dl_queue.pending_count():
        return
    _reconcile_idle_queue_state_locked()
    # Browserprozesse dürfen während eines minutenlangen Provider-Cooldowns
    # nicht weiter CPU und RAM belegen. Ein späterer Retry erzeugt den Pool bei
    # Bedarf neu.
    if state.voe_pool is not None:
        log("Schließe Browser-Pool …")
        try:
            state.voe_pool.close()
        except Exception as exc:
            log(f"Browser-Close Fehler: {exc}", "warn")
        finally:
            state.voe_pool = None
    if state.embed_pool is not None:
        log("Schließe Embed-Pool …")
        try:
            state.embed_pool.close()
        except Exception as exc:
            log(f"Embed-Close Fehler: {exc}", "warn")
        finally:
            state.embed_pool = None
    # Während eines Provider-Cooldowns noch nicht „fertig" melden: Die offenen
    # Claims werden nach einer einzelnen erfolgreichen Probe fortgesetzt.
    if state.provider_waiting_jobs:
        log("Downloadlauf pausiert – Episoden warten auf den SerienStream-Provider.")
        return
    successful_jobs = len(state.done_slugs)
    failed_jobs = max(0, state.done_jobs - successful_jobs)
    log(f"Downloadlauf beendet: {successful_jobs} erfolgreich, {failed_jobs} fehlgeschlagen.")
    broadcast({
        "type": "queue_done",
        "done_jobs": state.done_jobs,
        "total_jobs": state.total_jobs,
        "successful_jobs": successful_jobs,
        "failed_jobs": failed_jobs,
    })
    _updater_wake_event.set()


state.dl_queue.on_queue_done = on_queue_done


def _pause_downloads_for_update_restart() -> int:
    """Stoppt die physische Queue, ohne ihre persistenten Claims zu verlieren."""
    with state.queue_lifecycle_lock:
        with state.queue_claim_lock:
            preserved = set(state.picked)
            with state.download_state_lock:
                previous_counted = set(state.counted_queue_slugs)
                # Abbruch-Callbacks dürfen die gespeicherten Slugs nicht als
                # fachlich abgeschlossen verbuchen.
                state.counted_queue_slugs.clear()
            previous_waiting = dict(state.provider_waiting_jobs)
            state.provider_waiting_jobs.clear()
            if not _persist_queue_state():
                with state.download_state_lock:
                    state.counted_queue_slugs.update(previous_counted)
                state.provider_waiting_jobs.update(previous_waiting)
                raise RuntimeError(
                    "Queue-Zustand konnte vor dem Update nicht gesichert werden."
                )
        state.dl_queue.cancel_all(preserve_resume=True)

    # Laufende yt-dlp-Prozesse und Browser-Tabs möglichst sauber beenden, bevor
    # execv den Server ersetzt. Nach spätestens 20 Sekunden übernimmt der
    # Prozessneustart; die Queue-Claims sind zu diesem Zeitpunkt bereits sicher.
    deadline = time.monotonic() + 20
    while state.dl_queue.active_count() and time.monotonic() < deadline:
        time.sleep(0.1)

    if state.hoster_extract_lock.acquire(timeout=10):
        try:
            for attr in ("voe_pool", "embed_pool"):
                pool = getattr(state, attr)
                if pool is None:
                    continue
                try:
                    pool.close()
                except Exception as exc:
                    log(f"Browser-Close vor Update fehlgeschlagen: {exc}", "warn")
                finally:
                    setattr(state, attr, None)
        finally:
            state.hoster_extract_lock.release()
    return len(preserved)


def _canonical_hoster_name(provider_name: str, resolved_url: str) -> str:
    """Bestimmt den Extraktor-Zweig (voe/doodstream/…) aus Provider-Label +
    aufgelöster Domain. VOE nutzt rotierende Mirror-Domains, daher zählt hier
    zuerst das Label."""
    p = (provider_name or "").lower()
    dom = urlparse(resolved_url or "").netloc.lower()
    if "voe" in p or "voe" in dom:
        return "voe"
    if "dood" in p or any(k in dom for k in ("dood", "vide0", "d000d", "d0o0d", "dooood", "ds2play")):
        return "doodstream"
    if "vidara" in p or any(key in dom for key in (
        "vidara", "vidmatrix", "vidchamp", "vidachamp", "vidavaca",
        "viewdara", "thebesthost",
    )):
        return "vidara"
    if "vidsonic" in p or "vidsonic" in dom:
        return "vidsonic"
    if "firestream" in p or "firestream" in dom:
        return "firestream"
    if (
        "fsst" in p or "vidhide" in p or "embed4me" in p or "seekplays" in p
        or any(key in dom for key in (
            "fsst", "incvideo", "kinoger.be", "embed4me", "seekplays",
        ))
    ):
        return "kinoger"
    return p


def _mark_serienstream_blocked(reason: str, error: str = "") -> dict:
    current = state.provider_health.status("serienstream")
    if current["state"] == COOLDOWN and current["remaining_seconds"] > 0:
        return current
    updated = state.provider_health.mark_blocked("serienstream", reason, error)
    minutes = max(1, int((updated["next_probe_at"] - time.time() + 59) // 60))
    label = "erneut blockiert" if int(updated["failure_count"]) > 1 else "Gate erkannt"
    log(f"SerienStream-{label} – Provider für {minutes} Minuten pausiert.", "warn")
    broadcast({"type": "provider_status", "provider": serienstream_provider_status()})
    return updated


def _probe_serienstream_once(item: Optional[dict]) -> bool:
    """Führt genau einen kontrollierten SerienStream-Netzwerkrequest aus."""
    try:
        sto = get_sto_scraper()
        if item is not None:
            movie = item["movie"]
            redirect = next(
                (hoster for hoster in movie.hosters if sto.is_redirect_url(hoster.url)),
                None,
            )
            if redirect is not None:
                with state.sto_lock:
                    sto.reset_gate()
                    target = sto.resolve_play_url(redirect.url, referer=movie.url)
                    if target:
                        state.resolved_link_cache.put(redirect.url, target)
                if not target:
                    _mark_serienstream_blocked(
                        sto.last_block_reason or "captcha_gate", "Provider-Probe blockiert",
                    )
                    return False
                # Das erfolgreiche Probe-Ergebnis wiederverwenden, ohne die
                # Quell-URL im Movie zu verlieren. Ein Download-Retry kann den
                # Cache dadurch gezielt verwerfen und genau einmal neu auflösen.
                item["probe_verified_redirect"] = True
                state.fp_movies[item["slug"]] = movie
                return True
            requested_slug = item["slug"]
            source_slug = (
                monster_source_episode_slug(requested_slug)
                if parse_monster_virtual_episode(requested_slug) is not None
                else None
            ) or requested_slug
            with state.sto_lock:
                sto.reset_gate()
                movie = _apply_provider_metadata(
                    sto.get_movie(source_slug), "serienstream",
                )
            if movie and movie.hosters:
                item["movie"] = movie
                state.fp_movies[requested_slug] = movie
                if source_slug != requested_slug:
                    item["probe_verified_monster_episode"] = True
                return True
            raise RuntimeError("Episodenseite lieferte keine Hoster")
        with state.sto_lock:
            sto.reset_gate()
            html = sto.session.get("https://serienstream.to/", fast=True)
        if not html:
            raise RuntimeError("Leere Provider-Antwort")
        return True
    except ProviderBlockedError as exc:
        _mark_serienstream_blocked(exc.reason, str(exc))
    except Exception as exc:
        _mark_serienstream_blocked("probe_failed", str(exc))
    return False


def _waiting_retry_at(item: dict) -> float:
    """Recover an invalid per-episode deadline without blocking all retries.

    Waiting-job state may be reconstructed after a crash or be supplied by a
    provider callback. A single malformed/non-finite deadline must not poison
    the shared retry worker. Use an already-due value so the ordinary provider
    cooldown and source retry logic can calculate a fresh valid deadline.
    """
    try:
        deadline = float(item.get("next_retry_at", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return deadline if math.isfinite(deadline) and deadline >= 0 else 0.0


def _waiting_retry_due(item: dict, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return now >= _waiting_retry_at(item)


def _resume_waiting_provider_jobs(first_item: Optional[dict] = None) -> bool:
    return _retry_one_waiting_episode(HEALTHY, first_item)


def _execute_provider_probe(item: Optional[dict]) -> None:
    log("SerienStream-Probe gestartet.")
    with state.queue_prepare_lock:
        from providers.sentinel_runtime import runtime_recovery
        with runtime_recovery("serienstream"):
            successful = _probe_serienstream_once(item)
    if not successful:
        return
    reset_failures = bool(item and (
        item.pop("probe_verified_redirect", False)
        or item.pop("probe_verified_monster_episode", False)
    ))
    state.provider_health.mark_success(
        "serienstream",
        reset_failures=reset_failures,
    )
    log("SerienStream-Probe erfolgreich – Provider wieder verfügbar.")
    broadcast({"type": "provider_status", "provider": serienstream_provider_status()})
    _resume_waiting_provider_jobs(item)


def _retry_one_waiting_fallback() -> bool:
    """Run one background attempt while SerienStream remains in cooldown."""
    return _retry_one_waiting_episode(COOLDOWN)


def _retry_one_waiting_episode(provider_state: str, preferred: Optional[dict] = None) -> bool:
    """Reserve at most one retry, after scheduled preparations have had priority."""
    if not state.queue_prepare_lock.acquire(blocking=False):
        return False
    item = None
    try:
        status = state.provider_health.status("serienstream")
        if status["state"] != provider_state:
            return False
        if provider_state == COOLDOWN and status["remaining_seconds"] <= 0:
            return False
        if any(getattr(job, "is_preparation_job", False) for job in state.dl_queue.pending_jobs()
               + state.dl_queue.active_jobs()) or not getattr(state.dl_queue, "preparation_capacity", lambda: True)():
            return False
        with state.queue_claim_lock:
            now = time.time()
            waiting = state.provider_waiting_jobs
            for slug in list(waiting):
                if slug not in state.picked or slug not in state.counted_queue_slugs:
                    waiting.pop(slug)
            if (preferred is not None
                    and waiting.get(preferred["slug"]) is preferred
                    and _waiting_retry_due(preferred, now)):
                item = preferred
            else:
                item = min(
                    (candidate for candidate in waiting.values()
                     if _waiting_retry_due(candidate, now)),
                    key=_waiting_retry_at,
                    default=None,
                )
            if item is None:
                return False
            slug = item["slug"]
            waiting.pop(slug)
            state.preparing_queue_slugs.add(slug)
            _update_queue_job(slug, persist=False, status="preparing")
        parsed = parse_episode_slug(slug)
        label = f"S{parsed[1]:02d}E{parsed[2]:02d}" if parsed else slug
        log(f"Quellen-Wiederholung gestartet: {label}.")
        broadcast({"type": "queue_update", "queue": build_queue_payload()})
        queued = run_download_queue(
            [(item["movie"], slug)],
            item["out_root"],
            movie_fallbacks=item["movie_fallbacks"],
            fallback_only=provider_state == COOLDOWN,
        )
        if slug not in (queued or ()) and _queue_slug_claimed(slug):
            raise RuntimeError("Quellenprüfung endete ohne Ergebnis")
        return True
    except Exception as exc:
        if item is None:
            raise
        log(f"Quellen-Wiederholung für «{slug}» fehlgeschlagen: {exc}", "warn")
        reason = (
            "provider_gate" if provider_state == COOLDOWN and item.get("wait_reason") == "provider_gate"
            else "retry_interrupted"
        )
        _defer_provider_episode(
            item["movie"], slug, item["out_root"], item["movie_fallbacks"], reason=reason,
        )
        return True
    finally:
        if item is not None:
            with state.queue_claim_lock:
                state.preparing_queue_slugs.discard(item["slug"])
        state.queue_prepare_lock.release()
        if item is not None:
            broadcast({"type": "queue_update", "queue": build_queue_payload()})


def _provider_retry_worker() -> None:
    next_fallback_retry = time.monotonic()
    try:
        while True:
            try:
                with state.queue_claim_lock:
                    waiting = list(state.provider_waiting_jobs.values())
                if not waiting:
                    return

                now = time.time()
                due = [item for item in waiting if _waiting_retry_due(item, now)]
                next_due = min(
                    (_waiting_retry_at(item) for item in waiting),
                    default=now,
                )
                due_delay = max(0.0, next_due - now)
                status = state.provider_health.status("serienstream")

                if status["state"] == HEALTHY:
                    if due:
                        _resume_waiting_provider_jobs()
                    # Yield after each retry, including when a foreground job
                    # owns the preparation slot.
                    state.provider_retry_wake_event.wait(2 if due else min(30, max(1.0, due_delay)))
                    state.provider_retry_wake_event.clear()
                    continue

                if status["state"] == PROBING:
                    state.provider_retry_wake_event.wait(1)
                    state.provider_retry_wake_event.clear()
                    continue

                if status["remaining_seconds"] > 0:
                    fallback_delay = max(0.0, next_fallback_retry - time.monotonic())
                    if due and fallback_delay <= 0:
                        if _retry_one_waiting_fallback():
                            next_fallback_retry = (
                                time.monotonic() + appconfig.SERIES_FALLBACK_RETRY_SECONDS
                            )
                        else:
                            next_fallback_retry = time.monotonic() + 5
                        continue
                    waits = [30.0, float(status["remaining_seconds"])]
                    if fallback_delay > 0:
                        waits.append(fallback_delay)
                    if due_delay > 0:
                        waits.append(due_delay)
                    state.provider_retry_wake_event.wait(max(0.1, min(waits)))
                    state.provider_retry_wake_event.clear()
                    continue

                if state.provider_health.begin_probe("serienstream"):
                    item = next((candidate for candidate in due
                                 if provider_for_value(candidate["slug"]) == "serienstream"), None)
                    _execute_provider_probe(item)
                else:
                    state.provider_retry_wake_event.wait(1)
                    state.provider_retry_wake_event.clear()
            except Exception as exc:
                # A status/probe exception must not kill the only worker and
                # trigger immediate thread-spawn retries in the finally block.
                log(f"Provider-Retry fehlgeschlagen, erneuter Versuch: {exc}", "warn")
                time.sleep(10)
    finally:
        with state.queue_claim_lock:
            state.provider_retry_worker_running = False
            restart = bool(state.provider_waiting_jobs)
        if restart:
            _ensure_provider_retry_worker()


def _ensure_provider_retry_worker() -> None:
    with state.queue_claim_lock:
        if state.provider_retry_worker_running or not state.provider_waiting_jobs:
            return
        state.provider_retry_worker_running = True
    threading.Thread(target=_provider_retry_worker, daemon=True).start()


def _defer_provider_episode(
    movie: FilmpalastMovie,
    slug: str,
    out_root: Path,
    movie_fallbacks: Optional[Dict[str, List[FilmpalastMovie]]] = None,
    *,
    reason: str = "provider_gate",
    sources=(),
) -> bool:
    """Behält eine Episode bei temporären Provider-/Quellenproblemen offen."""
    exhausted = False
    with state.queue_claim_lock:
        if slug not in state.picked or slug not in state.counted_queue_slugs:
            return False
        logical = _queue_job_for_slug(slug) or {}
        now = time.time()
        source_retry_count = int(logical.get("source_retry_count") or 0)
        started_at = float(logical.get("source_retry_started_at") or 0)
        fingerprints = set(logical.get("source_retry_fingerprints") or ())
        fingerprints.update(episode_source_fingerprints(sources))
        if reason in {"source_unavailable", "language_unavailable"}:
            language_wait = reason == "language_unavailable"
            source_retry_count, started_at, next_retry_at, exhausted = source_retry_after_failure(
                logical, now, minimum_delay=15 * 60 if language_wait else 0,
            )
            language = str(logical.get("content_language") or "").upper()
            error = (f"Wartet auf passende Stream-Sprache ({language})" if language_wait
                     else "Noch keine nutzbare Quelle verfügbar")
        elif reason == "retry_interrupted":
            next_retry_at = now + SOURCE_RETRY_BASE_SECONDS
            error = "Quellenprüfung unterbrochen"
        else:
            next_probe_at = float(state.provider_health.next_probe_at("serienstream") or 0)
            next_retry_at = min(max(now, next_probe_at), now + appconfig.SERIES_FALLBACK_RETRY_SECONDS)
            error = "Provider vorübergehend pausiert"
        retry = {
            "source_retry_count": source_retry_count,
            "source_retry_started_at": started_at,
            "source_retry_fingerprints": sorted(fingerprints)[:256],
        }
        if exhausted:
            _update_queue_job(
                slug, persist=False, wait_reason="source_exhausted", next_retry_at=0.0,
                **retry,
            )
        else:
            _park_episode_retry(movie, slug, out_root, movie_fallbacks, reason, next_retry_at, error, retry)
    if exhausted:
        on_job_done(
            False, "Keine nutzbare Quelle gefunden", movie.title, Path(""), slug=slug,
            job_id=str(logical.get("job_id") or ""), attempt_id=str(logical.get("attempt_id") or ""),
        )
        return True
    _persist_queue_state()
    broadcast({"type": "queue_update", "queue": build_queue_payload()})
    _ensure_provider_retry_worker()
    return True


def _park_episode_retry(movie, slug, out_root, movie_fallbacks, reason, next_retry_at, error, retry):
    # A source-less episode is intentionally moved behind currently
    # actionable work. Repeated failures therefore rotate fairly instead
    # of pinning the front of a very large logical queue.
    if reason in {"source_unavailable", "language_unavailable"}:
        state.provider_waiting_jobs.pop(slug, None)
    state.provider_waiting_jobs[slug] = {
        "movie": movie,
        "slug": slug,
        "out_root": Path(out_root),
        "movie_fallbacks": movie_fallbacks,
        "wait_reason": reason,
        "next_retry_at": next_retry_at,
    }
    _update_queue_job(
        slug,
        persist=False,
        status="waiting_provider",
        next_retry_at=next_retry_at,
        wait_reason=reason,
        error=error,
        progress=0.0,
        downloaded_bytes=0,
        total_bytes=0,
        speed_bps=0.0,
        eta_seconds=0,
        **retry,
    )
    if reason in {"source_unavailable", "language_unavailable"}:
        job_id = state.queue_job_by_slug.get(slug)
        if job_id and hasattr(state.queue_jobs, "move_to_end"):
            state.queue_jobs.move_to_end(job_id)


def _episode_fallback_aliases(movie_slug: str, title: str) -> tuple[str, ...]:
    """Liefert alternative Katalogtitel fuer eine Episode.

    serienstream zeigt haeufig den deutschen Titel, waehrend ein Backup den
    Originaltitel fuehrt. Der Serien-Slug, Watchlist-Aliase und TMDB schliessen
    diese Luecke, ohne unscharfe Episodenmatches zuzulassen.
    """
    values: List[str] = []
    parsed = parse_episode_slug(movie_slug)
    base_slug = parsed[0] if parsed else movie_slug
    tmdb_id = tmdb_embed_series_id(base_slug)
    slug_title = _series_search_title(base_slug)
    if slug_title and not tmdb_id:
        values.append(slug_title)

    with state.watchlist_lock:
        entry = watchlist_lookup(base_slug)
        if entry:
            tmdb_id = str(entry.get("tmdb_id") or "") or tmdb_id
            values.append(str(entry.get("title") or ""))
            values.extend(str(value or "") for value in entry.get("aliases") or [])
    try:
        tmdb = get_tmdb_series(title, tmdb_id)
    except Exception as exc:
        log(f"  TMDB-Aliase fuer Serien-Fallback nicht ladbar: {exc}", "warn")
        tmdb = None
    if tmdb:
        values.extend((
            str(tmdb.get("title") or ""),
            str(tmdb.get("original_title") or ""),
        ))

    seen = {_norm_title(title)}
    aliases: List[str] = []
    for value in values:
        value = " ".join(value.split()).strip()
        key = _norm_title(value)
        if not key or key in seen:
            continue
        seen.add(key)
        aliases.append(value)
    return tuple(aliases)


def _fallback_get_series(provider: str, title: str, tmdb_id: str = "") -> Optional[FilmpalastSeries]:
    from features.episode_source_probe import catalog_probe_locks
    lock = catalog_probe_locks.get(provider)
    if lock is None:
        return _fallback_get_series_unlocked(provider, title, tmdb_id)
    with lock:
        return _fallback_get_series_unlocked(provider, title, tmdb_id)


def _fallback_get_series_unlocked(
    provider: str, title: str, tmdb_id: str = "",
) -> Optional[FilmpalastSeries]:
    """Lädt eine exakt passende Serie und cached das Ergebnis für weitere Episoden."""
    huhu_id = str(tmdb_id or "").strip() if provider == "huhu" else ""
    huhu_id = huhu_id if huhu_id.isascii() and huhu_id.isdecimal() else ""
    key = f"huhu:tmdb:{huhu_id}" if huhu_id else f"{provider}:{_norm_title(title)}"
    error_key = "huhu:tmdb" if huhu_id else provider
    now = time.time()
    with state.fallback_series_cache_lock:
        provider_error = state.fallback_provider_errors.get(error_key)
        if provider_error and provider_error[0] > now:
            return None
        state.fallback_provider_errors.pop(error_key, None)
        cached = state.fallback_series_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]
        state.fallback_series_cache.pop(key, None)
    series: Optional[FilmpalastSeries] = None
    matched = False
    try:
        if huhu_id:
            matched = True
            series = _load_series_for_provider(provider, f"huhu:{huhu_id}:tmdb")
        else:
            results = _search_series_for_provider(provider, title)
            wanted = _norm_title(title)
            best = next(
                (result for result in results if _norm_title(result.title) == wanted),
                None,
            )
            if provider == "aniworld":
                exact = [result for result in results if _norm_title(result.title) == wanted]
                if not exact:
                    exact = [result for result in results if wanted in {
                        _norm_title(value) for value in getattr(result, "_fallback_aliases", ())
                    }]
                # Never choose an arbitrary remake or similarly named anime.
                best = exact[0] if len({result.base_slug for result in exact}) == 1 else None
            if best and provider == "kinoking" and tmdb_id:
                result_tmdb = str(getattr(best, "tmdb_id", "") or "")
                if result_tmdb != tmdb_id:
                    best = None
            matched = best is not None
            series = _load_series_for_provider(provider, best.sample_slug) if best else None
    except Exception as exc:
        label = PROVIDER_LABELS.get(provider, provider)
        log(f"  {label}-Fallback-Suche vorübergehend nicht erreichbar: {exc}", "warn")
        # Netzwerk-/Cloudflare-Fehler sind kein bestaetigtes "nicht vorhanden".
        # Nur eine kurze providerweite Sperre verhindert, dass derselbe Fehler
        # fuer jeden Alias und jede Episode sofort erneut ausgelöst wird.
        with state.fallback_series_cache_lock:
            state.fallback_provider_errors[error_key] = (
                now + appconfig.SERIES_PROVIDER_TRANSIENT_ERROR_TTL_SECONDS,
                str(exc),
            )
        return None
    with state.fallback_series_cache_lock:
        state.fallback_provider_errors.pop(error_key, None)
    if provider in {"flixitv", "kinoking", "movie2k", "hdfilme_family"} and series and _norm_title(series.title) != _norm_title(title):
        return None
    if provider == "aniworld" and series and _norm_title(title) not in {
        _norm_title(value) for value in (series.title, *getattr(series, "_fallback_aliases", ()))
    }:
        return None
    if series and not series.seasons:
        return None
    if matched and series is None:
        # Treffer vorhanden, Detailseite aber temporaer nicht ladbar.
        return None
    with state.fallback_series_cache_lock:
        state.fallback_series_cache[key] = (
            now + appconfig.SERIES_PROVIDER_FALLBACK_CACHE_TTL_SECONDS,
            series,
        )
    return series


# Nur als überschreibbarer Kompatibilitätspunkt für bestehende Integrationen;
# None bedeutet: immer die live konfigurierte Reihenfolge verwenden.
SERIES_FALLBACK_PROVIDERS: Optional[tuple[str, ...]] = None


def find_episode_fallbacks(
    title: str,
    season: int,
    episode: int,
    aliases: tuple[str, ...] = (),
    source_slug: str = "",
    excluded_providers: Optional[set[str]] = None,
    limit: int = 0,
    tmdb_id: str = "",
    raise_on_error: bool = False,
    content_languages=None,
) -> List[FilmpalastMovie]:
    """Find exact episode matches, loading only as many sources as requested."""
    movies: List[FilmpalastMovie] = []
    seen_urls: set[str] = set()
    search_titles: List[str] = []
    seen_titles: set[str] = set()
    for candidate in (title, *aliases):
        candidate = " ".join(str(candidate or "").split()).strip()
        key = _norm_title(candidate)
        if not key or key in seen_titles:
            continue
        seen_titles.add(key)
        search_titles.append(candidate)

    source_provider = provider_for_value(source_slug) if source_slug else ""
    skipped_providers = {
        str(provider or "").strip().casefold()
        for provider in (excluded_providers or set())
        if str(provider or "").strip()
    }
    tmdb_id = str(tmdb_id or "").strip()
    parsed_source = parse_episode_slug(source_slug)
    source_base_slug = parsed_source[0] if parsed_source else source_slug
    with state.watchlist_lock:
        watch_entry = watchlist_lookup(source_base_slug)
        if watch_entry and not tmdb_id:
            tmdb_id = str(watch_entry.get("tmdb_id") or "").strip()
    huhu_id = tmdb_id or (tmdb_embed_series_id(source_base_slug) if parsed_source else "")
    if content_languages is None:
        required = _queue_requested_language(source_slug) if source_slug else ""
        content_languages = [required] if required else subscription_content_languages(
            watch_entry or {"base_slug": source_base_slug}, state.content_languages,
            getattr(state, "subscription_content_languages", {}),
        )
    desired = {normalize_content_language(value) for value in content_languages} - {""}
    configured = backend_value("SERIES_FALLBACK_PROVIDERS")
    fallback_providers = episode_source_providers(
        configured or provider_priority("series"), () if configured else provider_priority("anime"),
    )
    for provider in fallback_providers:
        if provider == source_provider or provider in skipped_providers:
            continue
        lookup_id = huhu_id if provider == "huhu" else tmdb_id
        if provider == "huhu" and not lookup_id:
            reference = state.series_cache.get(source_base_slug)
            lookup_id = huhu_series_tmdb_id(title, getattr(reference, "year", ""), get_tmdb_series, _norm_title)
        series = None
        for search_title in search_titles:
            series = _fallback_get_series(provider, search_title, tmdb_id=lookup_id)
            if series:
                break
        if not series:
            continue
        if provider == "aniworld":
            reference = state.series_cache.get(source_base_slug)
            if reference:
                if reference.year and series.year and reference.year != series.year:
                    log("  AniWorld: Erscheinungsjahr passt nicht zur angeforderten Serie", "warn")
                    continue
                # Different season splits can silently turn the same S/E number
                # into a different episode. Do not guess an offset or flatten.
                numbering_mismatch = any(
                    {item.episode for item in episodes} !=
                    {item.episode for item in series.seasons.get(number, [])}
                    for number, episodes in reference.seasons.items()
                    if 0 < number <= season and episodes
                )
                if numbering_mismatch:
                    log("  AniWorld: abweichende Staffelzählung, kein sicherer Episoden-Fallback", "warn")
                    continue
        ep = next((e for e in series.seasons.get(season, []) if e.episode == episode), None)
        if not ep:
            label = PROVIDER_LABELS.get(provider, provider)
            log(f"  {label}: S{season:02d}E{episode:02d} nicht im Katalog", "warn")
            continue
        label = PROVIDER_LABELS.get(provider, provider)
        episode_slug = ep.slug
        if provider == "aniworld":
            language = next((value for value in ("de", "en", "ja")
                             if value in desired and value in ep.content_languages), "")
            if not language:
                log(f"  AniWorld: S{season:02d}E{episode:02d} ohne angeforderte Tonspur", "info")
                continue
            track = {"de": "dub", "en": "eng", "ja": "sub"}[language]
            episode_slug = aniworld_episode_slug(series.base_slug, track, season, episode)
        log(f"  → Fallback {label}: S{season:02d}E{episode:02d} gefunden, lade Hoster …")
        try:
            movie = load_movie_for_slug(episode_slug)
        except Exception as exc:
            log(f"  {label}-Fallback Laden fehlgeschlagen: {exc}", "warn")
            if raise_on_error:
                raise
            movie = None
        if movie and movie.hosters and movie.url not in seen_urls:
            seen_urls.add(movie.url)
            movies.append(movie)
            if limit > 0 and len(movies) >= limit:
                break
            continue
        if raise_on_error and (movie is None or not movie.hosters):
            raise RuntimeError(f"{label}: Episodenquellen konnten nicht geprüft werden")
        log(f"  {label}: keine nutzbaren Hoster für die Episode", "warn")
    return movies


_SERVICE_EXPORTS = (
    "on_job_progress",
    "_failure_record",
    "_watchlist_retry_allowed",
    "on_job_done",
    "_refresh_jellyfin_after_download_once",
    "refresh_jellyfin_after_download",
    "on_queue_done",
    "_reconcile_idle_queue_state_locked",
    "_on_queue_done_locked",
    "_pause_downloads_for_update_restart",
    "_canonical_hoster_name",
    "_mark_serienstream_blocked",
    "_probe_serienstream_once",
    "_resume_waiting_provider_jobs",
    "_execute_provider_probe",
    "_retry_one_waiting_fallback",
    "_provider_retry_worker",
    "_ensure_provider_retry_worker",
    "SOURCE_RETRY_BASE_SECONDS",
    "SOURCE_RETRY_MAX_SECONDS",
    "SOURCE_RETRY_BUDGET_SECONDS",
    "SOURCE_RETRY_MIN_ATTEMPTS",
    "_defer_provider_episode",
    "_episode_fallback_aliases",
    "_fallback_get_series",
    "SERIES_FALLBACK_PROVIDERS",
    "find_episode_fallbacks",
)
publish_service(globals(), _SERVICE_EXPORTS)
