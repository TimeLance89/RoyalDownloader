import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.queue_jobs import new_job
import server
from media.hoster_intel import HosterIntel
from media.provider_health import ProviderHealth
from media.resolved_link_cache import ResolvedLinkCache
from providers.models import (
    FilmpalastMovie,
    FilmpalastSeries,
    FilmpalastSeriesResult,
    HosterInfo,
    SeriesEpisode,
)


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    server.state.provider_health = ProviderHealth(
        tmp_path / "provider-health.json",
        initial_cooldown=10,
        maximum_cooldown=40,
    )
    server.state.resolved_link_cache = ResolvedLinkCache(
        tmp_path / "resolved-links.json", ttl_seconds=60,
    )
    server.state.hoster_intel = HosterIntel(tmp_path / "hoster-intel.json")
    server.state.picked.clear()
    server.state.queue_jobs.clear()
    server.state.queue_job_by_slug.clear()
    server.state.queue_history.clear()
    server.state.fp_movies.clear()
    server.state.counted_queue_slugs.clear()
    server.state.preparing_queue_slugs.clear()
    server.state.provider_waiting_jobs.clear()
    server.state.queue_content_keys.clear()
    server.state.fallback_series_cache.clear()
    server.state.fallback_provider_errors.clear()
    server.state.series_cache.clear()
    server.state.done_slugs.clear()
    server.state.total_jobs = 0
    server.state.done_jobs = 0
    monkeypatch.setattr(server, "broadcast", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(server, "_persist_queue_state", lambda: None)
    monkeypatch.setattr(server, "_ensure_provider_retry_worker", lambda: None)


def episode_movie(provider, slug, title="Exact Show S02E04", hosters=True):
    url = (
        f"https://serienstream.to/{slug}"
        if provider == "serienstream"
        else f"https://{provider}.invalid/{slug}"
    )
    return FilmpalastMovie(
        title=title,
        url=url,
        provider=provider,
        hosters=[HosterInfo("Direct", f"https://cdn.invalid/{slug}.m3u8")] if hosters else [],
    )


def test_german_queue_accepts_valid_media_with_untagged_audio(monkeypatch, tmp_path):
    import json
    from subprocess import CompletedProcess

    from application_services import storage_autopilot_runtime
    from media import downloader

    slug = "moflix:123:exact-show-s02e04"
    movie = episode_movie("moflix", slug)
    stored = new_job(slug)
    stored["content_language"] = "de"
    server.state.queue_jobs[stored["job_id"]] = stored
    server.state.queue_job_by_slug[slug] = stored["job_id"]
    server.state.picked.add(slug)
    pending = []
    monkeypatch.setattr(server.state, "dl_queue", SimpleNamespace(add=pending.append, add_front=pending.append))
    monkeypatch.setattr(storage_autopilot_runtime, "place_download", lambda job, path, **_: path)
    monkeypatch.setattr(downloader, "MIN_MEDIA_BYTES", 1)
    monkeypatch.setattr(downloader.subprocess, "run", lambda cmd, **_: CompletedProcess(
        cmd, 0, json.dumps({
            "streams": [{"codec_type": "video"},
                        {"codec_type": "audio"}],
            "format": {"duration": "2400"},
        }), "",
    ))
    result = server._HosterResult()
    result.content_language = "de"
    result.stream_info = ("https://cdn.invalid/media.mp4", "mp4")
    target = tmp_path / "episode.mp4"
    assert server._enqueue_hoster_attempt(
        movie, slug, target, result, set(), set(), [], [movie], 0, [True], set(),
    )
    job = pending[0]
    job.staging_path.parent.mkdir(parents=True)
    job.staging_path.write_bytes(b"media")

    assert job._finalize()[0]
    assert target.is_file()


def test_series_preparations_share_one_scheduler_group():
    first = server._QueuePreparationJob([], Path("/tmp/one"))
    second = server._QueuePreparationJob([], Path("/tmp/two"))

    assert first.is_preparation_job is True
    assert first.host_group == second.host_group == "__series_preparation__"


def test_movie_preparation_has_priority_over_series_episode():
    movie = episode_movie("filmpalast", "movie", title="A Movie")
    episode = episode_movie(
        "serienstream", "serienstream:exact-show-s02e04",
    )
    movie_job = server._QueuePreparationJob([(movie, "filmpalast:a-movie")], Path("/tmp"))
    series_job = server._QueuePreparationJob(
        [(episode, "serienstream:exact-show-s02e04")], Path("/tmp"),
    )

    assert movie_job.queue_priority < series_job.queue_priority


def test_two_preparations_can_progress_without_global_head_of_line_blocking():
    slots = server._PreparationSlots(2)

    assert slots.acquire(blocking=False)
    assert slots.acquire(blocking=False)
    assert not slots.acquire(blocking=False)
    assert slots.locked()

    slots.release()
    assert slots.locked()
    slots.release()
    assert not slots.locked()


@pytest.mark.parametrize("serienstream_works", [True, False])
def test_healthy_serienstream_is_tried_first(monkeypatch, tmp_path, serienstream_works):
    slug = "serienstream:exact-show-s02e04"
    primary = episode_movie("serienstream", slug)
    fallback = episode_movie("filmpalast", "fallback")
    server.state.picked.add(slug)
    calls = []
    monkeypatch.setattr(server, "provider_priority", lambda kind: ["serienstream", "filmpalast"] if kind == "series" else [])
    monkeypatch.setattr(server, "_episode_fallback_aliases", lambda *_: ())
    monkeypatch.setattr(server, "find_episode_fallbacks", lambda *args, **kwargs: calls.append(("search",)) or [fallback])
    monkeypatch.setattr(server, "load_movie_for_slug", lambda value: calls.append(("load", value)) or primary)

    def extract(candidate, *_args, **_kwargs):
        calls.append(("extract", candidate.provider))
        works = candidate is fallback or serienstream_works
        return SimpleNamespace(stream_info=("stream", "hls") if works else None, gated=False)

    monkeypatch.setattr(server, "_extract_from_movie", extract)
    monkeypatch.setattr(server, "_enqueue_hoster_attempt", lambda **kwargs: calls.append(("enqueue", kwargs["movie"].provider)) or True)
    assert server.run_download_queue([(episode_movie("serienstream", slug, hosters=False), slug)],
                                     tmp_path, start_queue=False) == {slug}
    if serienstream_works:
        # Andere Anbieter werden gar nicht erst durchsucht.
        assert calls == [("load", slug), ("extract", "serienstream"), ("enqueue", "serienstream")]
    else:
        assert calls == [("load", slug), ("extract", "serienstream"), ("search",),
                         ("extract", "filmpalast"), ("enqueue", "filmpalast")]


def test_gate_during_episode_switches_to_next_provider_without_waiting(monkeypatch, tmp_path):
    slug = "serienstream:exact-show-s02e04"
    primary = episode_movie("serienstream", slug)
    fallback = episode_movie("filmpalast", "fallback")
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    calls = []
    monkeypatch.setattr(server, "provider_priority", lambda kind: ["serienstream", "filmpalast"] if kind == "series" else [])
    monkeypatch.setattr(server, "_episode_fallback_aliases", lambda *_: ())
    monkeypatch.setattr(server, "find_episode_fallbacks", lambda *args, **kwargs: [fallback])
    monkeypatch.setattr(server, "load_movie_for_slug", lambda value: primary)

    def extract(candidate, *_args, **_kwargs):
        calls.append(candidate.provider)
        if candidate is primary:
            server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
            return SimpleNamespace(stream_info=None, gated=True)
        return SimpleNamespace(stream_info=("stream", "hls"), gated=False)

    monkeypatch.setattr(server, "_extract_from_movie", extract)
    enqueued = []
    monkeypatch.setattr(server, "_enqueue_hoster_attempt", lambda **kwargs: enqueued.append(kwargs["movie"].provider) or True)
    assert server.run_download_queue([(episode_movie("serienstream", slug, hosters=False), slug)],
                                     tmp_path, start_queue=False) == {slug}
    assert calls == ["serienstream", "filmpalast"]
    assert enqueued == ["filmpalast"]
    assert slug not in server.state.provider_waiting_jobs


def test_blocked_serienstream_is_skipped_until_probe(monkeypatch, tmp_path):
    slug = "serienstream:exact-show-s02e04"
    fallback = episode_movie("filmpalast", "fallback")
    server.state.picked.add(slug)
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    loads = []
    monkeypatch.setattr(server, "provider_priority", lambda kind: ["filmpalast"] if kind == "series" else [])
    monkeypatch.setattr(server, "_episode_fallback_aliases", lambda *_: ())
    monkeypatch.setattr(server, "find_episode_fallbacks", lambda *args, **kwargs: [fallback])
    monkeypatch.setattr(server, "load_movie_for_slug", lambda value: loads.append(value))
    monkeypatch.setattr(server, "_extract_from_movie", lambda candidate, *_a, **_k: SimpleNamespace(
        stream_info=("stream", "hls") if candidate is fallback else None, gated=False))
    enqueued = []
    monkeypatch.setattr(server, "_enqueue_hoster_attempt", lambda **kwargs: enqueued.append(kwargs["movie"].provider) or True)
    assert server.run_download_queue([(episode_movie("serienstream", slug, hosters=False), slug)],
                                     tmp_path, start_queue=False) == {slug}
    assert loads == []
    assert enqueued == ["filmpalast"]


def test_queue_add_twenty_episodes_does_not_load_pages(monkeypatch):
    slugs = [f"serienstream:exact-show-s01e{i:02d}" for i in range(1, 21)]
    calls = []
    monkeypatch.setattr(server, "load_movie_for_slug", lambda slug: calls.append(slug))
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    monkeypatch.setattr(server, "_enqueue_automatic_downloads", lambda values, **_kwargs: set(values))
    response = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=slugs)))
    assert response["added"] == 20
    assert calls == []
    assert all(not server.state.fp_movies[slug].hosters for slug in slugs)


def test_unverified_selection_is_persisted_with_language_before_background_preparation(monkeypatch):
    slugs = [f"serienstream:exact-show-s01e{i:02d}" for i in range(1, 5)]
    persisted = []
    monkeypatch.setattr(server.state, "content_languages", {"de"})
    monkeypatch.setattr(server, "load_movie_for_slug", lambda *_args: pytest.fail("acceptance must not wait for provider pages"))
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    monkeypatch.setattr(server, "_require_persistent_snapshot", lambda kind, snapshot: persisted.append((kind, snapshot)))

    def prepare(values, **_kwargs):
        assert persisted[0][0] == "queue"
        assert {job["slug"] for job in persisted[0][1]["jobs"]} == set(slugs)
        assert all(job["content_language"] == "de" for job in persisted[0][1]["jobs"])
        return set(values)

    monkeypatch.setattr(server, "_enqueue_automatic_downloads", prepare)
    response = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=slugs, source="web")))
    assert response["added"] == 4
    assert all(server._queue_job_for_slug(slug) for slug in slugs)
    duplicate = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=slugs, source="web")))
    assert duplicate["added"] == 0
    assert len(server.state.queue_jobs) == 4


def test_queue_add_after_550_pending_jobs_preserves_new_entry(monkeypatch):
    for episode in range(1, 551):
        slug = f"serienstream:existing-show-s01e{episode:03d}"
        job = new_job(slug)
        server.state.picked.add(slug)
        server.state.counted_queue_slugs.add(slug)
        server.state.queue_jobs[job["job_id"]] = job
        server.state.queue_job_by_slug[slug] = job["job_id"]

    new_slug = "serienstream:new-show-s01e001"
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    monkeypatch.setattr(server, "_require_persistent_snapshot", lambda *_args: None)
    monkeypatch.setattr(server, "_enqueue_automatic_downloads", lambda values, **_kwargs: set(values))

    response = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=[new_slug])))

    assert response["added"] == 1
    assert response["queue"]["count"] == 551
    assert new_slug in server.state.picked
    assert server.state.queue_job_by_slug[new_slug] in server.state.queue_jobs


def test_queue_add_rejects_known_scheduled_episode(monkeypatch):
    slug = "serienstream:exact-show-s01e06"
    server.state.series_cache["serienstream:exact-show"] = FilmpalastSeries(
        title="Exact Show",
        base_slug="serienstream:exact-show",
        url="https://serienstream.to/serie/exact-show",
        seasons={1: [SeriesEpisode(
            1, 6, slug, "https://serienstream.to/serie/exact-show/staffel-1/episode-6",
            release_at="2099-08-12T00:00:00+02:00",
            release_label="12.08.2099 · 00:00",
        )]},
    )
    monkeypatch.setattr(server, "_enqueue_automatic_downloads", lambda values, **_kwargs: set(values))

    response = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=[slug])))

    assert response["added"] == 0
    assert response["skipped_details"][slug] == "noch nicht veröffentlicht (ab 12.08.2099 · 00:00)"
    assert slug not in server.state.picked


def test_scheduled_episode_with_confirmed_track_can_enter_queue(monkeypatch):
    from features.episode_language_probe import EpisodeLanguageProbes

    slug = "serienstream:confirmed-s04e21"
    base = "serienstream:confirmed"
    server.state.series_cache[base] = FilmpalastSeries(
        "Confirmed", base, "https://serienstream.to/serie/confirmed",
        seasons={4: [SeriesEpisode(4, 21, slug, "https://serienstream.to/episode-21", release_label="Demnächst")]},
    )
    monkeypatch.setattr(server.state, "content_languages", {"de"})
    monkeypatch.setattr(server, "_content_already_available", lambda *_: (False, ""))
    monkeypatch.setattr(server, "_enqueue_automatic_downloads", lambda values, **_: set(values))
    probes = EpisodeLanguageProbes()
    monkeypatch.setattr("features.episode_language_probe.language_probes", probes)
    try:
        probes.record_release(slug, ["en"])
        rejected = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=[slug])))
        assert rejected["added"] == 0
        probes.record_release(slug, ["de"])
        accepted = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=[slug])))
        assert accepted["added"] == 1
    finally:
        probes.close()


def test_jellyfin_duplicate_protection_still_rejects_episode(monkeypatch):
    slug = "serienstream:exact-show-s01e01"
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (True, "in Jellyfin vorhanden"))
    monkeypatch.setattr(server, "_enqueue_automatic_downloads", lambda values, **_kwargs: set(values))
    response = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=[slug])))
    assert response["added"] == 0
    assert response["skipped_details"][slug] == "in Jellyfin vorhanden"
    assert slug not in server.state.picked


def test_series_queue_does_not_wait_for_stale_jellyfin_status(monkeypatch):
    slug = "serienstream:exact-show-s01e02"
    waits = []
    monkeypatch.setattr(
        server,
        "_content_already_available",
        lambda *_args: (True, "Jellyfin nicht erreichbar"),
    )
    monkeypatch.setattr(
        server,
        "wait_for_jellyfin_live_ready",
        lambda: waits.append(True) or False,
    )
    monkeypatch.setattr(server, "_enqueue_automatic_downloads", lambda values, **_kwargs: set(values))

    response = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=[slug])))

    assert response["added"] == 1
    assert waits == []


def test_movie_queue_waits_once_for_jellyfin_before_enqueue(monkeypatch):
    slugs = ["filmpalast:first", "filmpalast:second"]
    waits = []
    for slug in slugs:
        server.state.fp_movies[slug] = episode_movie("filmpalast", slug, title=slug)
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    monkeypatch.setattr(
        server,
        "wait_for_jellyfin_live_ready",
        lambda: waits.append(True) or True,
    )
    monkeypatch.setattr(server, "_enqueue_automatic_downloads", lambda values, **_kwargs: set(values))

    response = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=slugs)))

    assert response["added"] == 2
    assert waits == [True]


def test_movie_queue_stays_fail_closed_when_jellyfin_refresh_times_out(monkeypatch):
    slug = "filmpalast:offline"
    checks = []
    server.state.fp_movies[slug] = episode_movie("filmpalast", slug, title="Offline")
    monkeypatch.setattr(server, "wait_for_jellyfin_live_ready", lambda: False)
    monkeypatch.setattr(
        server,
        "_content_already_available",
        lambda *_args: checks.append(True) or (False, ""),
    )
    monkeypatch.setattr(server, "_enqueue_automatic_downloads", lambda values, **_kwargs: set(values))

    response = asyncio.run(server.api_queue_add(server.QueueAddBody(slugs=[slug])))

    assert response["added"] == 0
    assert "Jellyfin nicht erreichbar" in response["skipped_details"][slug]
    assert checks == []
    assert slug not in server.state.picked


def test_fallback_uses_exact_series_season_episode_and_ttl_cache(monkeypatch):
    result = FilmpalastSeriesResult(
        title="Exact Show", base_slug="filmpalast:exact", sample_slug="filmpalast:exact",
        sample_url="https://filmpalast.to/serien/exact",
    )
    series = FilmpalastSeries(
        title="Exact Show", base_slug="filmpalast:exact", url=result.sample_url,
        seasons={2: [SeriesEpisode(2, 4, "filmpalast:exact-show-s02e04", "https://x")]},
    )
    calls = {"search": 0, "load": 0}
    monkeypatch.setattr(server, "provider_priority", lambda _kind: ["serienstream", "filmpalast"])
    monkeypatch.setattr(server, "_search_series_for_provider", lambda *_args: (
        calls.__setitem__("search", calls["search"] + 1) or [
            FilmpalastSeriesResult("Exact Show Extra", "wrong", "wrong", "https://wrong"), result,
        ]
    ))
    monkeypatch.setattr(server, "_load_series_for_provider", lambda *_args: (
        calls.__setitem__("load", calls["load"] + 1) or series
    ))
    monkeypatch.setattr(server, "load_movie_for_slug", lambda slug: episode_movie("filmpalast", slug))
    first = server.find_episode_fallbacks("Exact Show", 2, 4, source_slug="serienstream:x-s02e04")
    second = server.find_episode_fallbacks("Exact Show", 2, 4, source_slug="serienstream:x-s02e04")
    missing = server.find_episode_fallbacks("Exact Show", 2, 5, source_slug="serienstream:x-s02e05")
    assert len(first) == len(second) == 1
    assert missing == []
    assert calls == {"search": 1, "load": 1}


def test_huhu_series_fallback_resolves_exact_tmdb_identity(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_search_series_for_provider", lambda *_: pytest.fail("title search"))
    monkeypatch.setattr(server, "_load_series_for_provider", lambda *args: calls.append(args))

    server._fallback_get_series("huhu", "Exact Show", tmdb_id="555123")
    assert calls == [("huhu", "huhu:555123:tmdb")]


def test_first_exact_fallback_starts_without_searching_later_providers(monkeypatch):
    moflix_series = FilmpalastSeries(
        title="Exact Show",
        base_slug="moflix:123:exact-show",
        url="https://moflix.test/series/123",
        seasons={2: [SeriesEpisode(2, 4, "moflix:123:exact-show-s02e04", "https://x")]},
    )
    calls = []
    monkeypatch.setattr(
        server, "provider_priority",
        lambda _kind: ["serienstream", "moflix", "huhu"],
    )
    monkeypatch.setattr(
        server, "_fallback_get_series",
        lambda provider, *_args, **_kwargs: calls.append(provider) or moflix_series,
    )
    monkeypatch.setattr(
        server, "load_movie_for_slug",
        lambda slug: episode_movie("moflix", slug),
    )

    results = server.find_episode_fallbacks(
        "Exact Show", 2, 4,
        source_slug="serienstream:exact-show-s02e04",
        limit=1,
    )

    assert [movie.provider for movie in results] == ["moflix"]
    assert calls == ["moflix"]


def test_network_error_is_not_negative_cached(monkeypatch):
    calls = {"count": 0}

    def fail(*_args):
        calls["count"] += 1
        raise ConnectionError("temporary")

    monkeypatch.setattr(server, "_search_series_for_provider", fail)
    assert server._fallback_get_series("filmpalast", "Exact Show") is None
    assert server._fallback_get_series("filmpalast", "Exact Show") is None
    assert calls["count"] == 1


def test_transient_provider_error_expires_without_negative_series_cache(monkeypatch):
    calls = {"count": 0}
    clock = {"now": 100.0}

    def fail(*_args):
        calls["count"] += 1
        raise ConnectionError("temporary")

    monkeypatch.setattr(server.time, "time", lambda: clock["now"])
    monkeypatch.setattr(server.appconfig, "SERIES_PROVIDER_TRANSIENT_ERROR_TTL_SECONDS", 10)
    monkeypatch.setattr(server, "_search_series_for_provider", fail)
    assert server._fallback_get_series("moflix", "Exact Show") is None
    clock["now"] += 9
    assert server._fallback_get_series("moflix", "Exact Show") is None
    clock["now"] += 2
    assert server._fallback_get_series("moflix", "Exact Show") is None
    assert calls["count"] == 2


def test_without_fallback_episode_stays_waiting_not_failed():
    slug = "serienstream:exact-show-s02e04"
    movie = episode_movie("serienstream", slug, hosters=False)
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    server.state.total_jobs = 1
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    assert server._defer_provider_episode(movie, slug, Path("/tmp"))
    payload = server.build_queue_payload()
    item = payload["groups"][0]["items"][0]
    assert item["status"] == "waiting_provider"
    assert slug in server.state.picked
    assert server.state.done_jobs == 0


def test_source_unavailable_episode_stays_pending_with_backoff(monkeypatch):
    slug = "serienstream:exact-show-s02e04"
    movie = episode_movie("serienstream", slug, hosters=False)
    job = new_job(slug, job_id="source-wait")
    server.state.queue_jobs[job["job_id"]] = job
    server.state.queue_job_by_slug[slug] = job["job_id"]
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    monkeypatch.setattr(server.time, "time", lambda: 1_000.0)

    assert server._defer_provider_episode(
        movie, slug, Path("/tmp"), reason="source_unavailable",
    )

    logical = server.state.queue_jobs["source-wait"]
    assert logical["status"] == "waiting_provider"
    assert logical["wait_reason"] == "source_unavailable"
    assert logical["source_retry_count"] == 1
    assert logical["next_retry_at"] == 1_300.0
    assert slug in server.state.provider_waiting_jobs
    assert server.state.queue_history == []
    assert server.state.done_jobs == 0


def test_source_budget_ends_job_but_records_subscription_sources(monkeypatch):
    slug = "serienstream:exact-show-s02e04"
    movie = episode_movie("serienstream", slug)
    now = 100_000.0
    job = new_job(slug, job_id="finished", created_at=now - 100_000)
    job.update(source_retry_started_at=now - server.SOURCE_RETRY_BUDGET_SECONDS, source_retry_count=8)
    server.state.queue_jobs[job["job_id"]] = job
    server.state.queue_job_by_slug[slug] = job["job_id"]
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    server.state.total_jobs = 1
    entry = {"base_slug": "serienstream:exact-show", "known_slugs": [slug]}
    monkeypatch.setattr(server.state, "watchlist", [entry])
    monkeypatch.setattr(server, "_persist_watchlist_background", lambda: True)
    monkeypatch.setattr(server.time, "time", lambda: now)

    assert server._defer_provider_episode(movie, slug, Path("/tmp"), reason="provider_gate")
    assert job["source_retry_count"] == 8
    assert slug in server.state.picked

    assert server._defer_provider_episode(
        movie, slug, Path("/tmp"), reason="source_unavailable", sources=[movie],
    )

    assert slug not in server.state.picked
    assert slug not in server.state.provider_waiting_jobs
    assert slug not in server.state.counted_queue_slugs
    terminal = server.state.queue_history[0]
    assert terminal["status"] == "failed"
    assert terminal["wait_reason"] == "source_exhausted"
    assert terminal["source_retry_count"] == 9
    assert terminal["error"] == "Keine nutzbare Quelle gefunden"
    record = entry["exhausted_source_retries"][slug]
    assert len(record["fingerprints"]) == 1
    assert record["fingerprints"] == terminal["source_retry_fingerprints"]

    retried = server._retry_queue_job(terminal["job_id"])
    assert retried["source_retry_count"] == 0
    assert retried["source_retry_started_at"] == 0
    assert retried["source_retry_fingerprints"] == []


def test_source_waiting_episode_rotates_behind_actionable_queue_work(monkeypatch):
    waiting_slug = "serienstream:exact-show-s02e04"
    ready_slug = "serienstream:exact-show-s02e05"
    waiting_job = new_job(waiting_slug, job_id="waiting-job")
    ready_job = new_job(ready_slug, job_id="ready-job")
    server.state.queue_jobs[waiting_job["job_id"]] = waiting_job
    server.state.queue_jobs[ready_job["job_id"]] = ready_job
    server.state.queue_job_by_slug[waiting_slug] = waiting_job["job_id"]
    server.state.queue_job_by_slug[ready_slug] = ready_job["job_id"]
    server.state.picked.update({waiting_slug, ready_slug})
    server.state.counted_queue_slugs.update({waiting_slug, ready_slug})
    monkeypatch.setattr(server.time, "time", lambda: 1_000.0)

    assert list(server.state.queue_jobs) == ["waiting-job", "ready-job"]
    assert server._defer_provider_episode(
        episode_movie("serienstream", waiting_slug, hosters=False),
        waiting_slug,
        Path("/tmp"),
        reason="source_unavailable",
    )

    assert list(server.state.queue_jobs) == ["ready-job", "waiting-job"]


def test_source_retry_worker_does_not_ignore_future_deadline(monkeypatch, tmp_path):
    slug = "serienstream:exact-show-s02e04"
    movie = episode_movie("serienstream", slug, hosters=False)
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    server.state.provider_waiting_jobs[slug] = {
        "slug": slug,
        "movie": movie,
        "out_root": tmp_path,
        "movie_fallbacks": None,
        "wait_reason": "source_unavailable",
        "next_retry_at": 2_000.0,
    }
    monkeypatch.setattr(server.time, "time", lambda: 1_000.0)
    monkeypatch.setattr(
        server,
        "run_download_queue",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("future source retry must not run early")
        ),
    )

    assert server._retry_one_waiting_fallback() is False
    assert slug in server.state.provider_waiting_jobs


def test_cooldown_queue_distinguishes_fallback_checks_from_provider_waits():
    checking_slug = "serienstream:exact-show-s02e04"
    waiting_slug = "serienstream:exact-show-s02e05"
    for slug in (checking_slug, waiting_slug):
        server.state.picked.add(slug)
        server.state.counted_queue_slugs.add(slug)
        server.state.fp_movies[slug] = episode_movie(
            "serienstream", slug, hosters=False,
        )
    server.state.provider_waiting_jobs[waiting_slug] = {
        "slug": waiting_slug,
        "movie": server.state.fp_movies[waiting_slug],
    }
    server.state.preparing_queue_slugs.add(checking_slug)
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")

    payload = server.build_queue_payload()
    items = {
        item["slug"]: item
        for group in payload["groups"]
        for item in group["items"]
    }
    status = payload["providers"]["serienstream"]

    assert items[checking_slug]["status"] == "checking_fallback"
    assert items[waiting_slug]["status"] == "waiting_provider"
    assert status["fallback_episode_count"] == 1
    assert status["checking_episode_count"] == 1
    assert status["queued_fallback_episode_count"] == 0
    assert status["waiting_episode_count"] == 1


def test_healthy_provider_marks_the_current_episode_as_preparing():
    slug = "serienstream:exact-show-s02e04"
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    server.state.preparing_queue_slugs.add(slug)
    server.state.fp_movies[slug] = episode_movie(
        "serienstream", slug, hosters=False,
    )

    payload = server.build_queue_payload()
    item = payload["groups"][0]["items"][0]

    assert item["status"] == "preparing_source"


def test_waiting_episode_retries_fallback_without_serienstream_probe(
    monkeypatch, tmp_path,
):
    slug = "serienstream:exact-show-s02e04"
    movie = episode_movie("serienstream", slug, hosters=False)
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    server.state.provider_waiting_jobs[slug] = {
        "slug": slug,
        "movie": movie,
        "out_root": tmp_path,
        "movie_fallbacks": None,
    }
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    calls = []
    monkeypatch.setattr(
        server,
        "run_download_queue",
        lambda jobs, out_root, movie_fallbacks=None, *, fallback_only=False: calls.append(
            (jobs, out_root, movie_fallbacks, fallback_only)
        ) or {slug},
    )
    monkeypatch.setattr(
        server,
        "_probe_serienstream_once",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("SerienStream probe must not run")
        ),
    )

    assert server._retry_one_waiting_fallback()
    assert len(calls) == 1
    assert calls[0][0] == [(movie, slug)]
    assert calls[0][3] is True
    assert slug not in server.state.provider_waiting_jobs
    assert slug not in server.state.preparing_queue_slugs
    assert not server.state.queue_prepare_lock.locked()


def test_waiting_episode_claim_survives_queue_persistence(monkeypatch, tmp_path):
    slug = "serienstream:exact-show-s02e04"
    queue_file = tmp_path / "download_queue.json"
    monkeypatch.setattr(server.appconfig, "_queue_file", lambda: queue_file)
    monkeypatch.setattr(server.appconfig, "_config_dir", lambda: tmp_path)
    assert server.appconfig.save_queue({slug})
    assert server.appconfig.load_queue() == [slug]


def test_remove_waiting_episode_removes_delayed_retry():
    slug = "serienstream:exact-show-s02e04"
    movie = episode_movie("serienstream", slug, hosters=False)
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    server.state.provider_waiting_jobs[slug] = {"slug": slug, "movie": movie}
    server._release_removed_queue_slugs({slug})
    assert slug not in server.state.picked
    assert slug not in server.state.provider_waiting_jobs
    assert slug not in server.state.counted_queue_slugs


def test_monster_virtual_probe_uses_exact_serienstream_source_slug(monkeypatch):
    requested_slug = "monster-tmdb:299939-s01e01"
    source_slug = "serienstream:monster-2022-s04e01"
    placeholder = FilmpalastMovie(
        title="Monster: The Lizzie Borden Story S01E01",
        url=requested_slug,
        provider="serienstream",
        hosters=[],
    )
    calls = []

    class FakeSto:
        last_block_reason = ""

        @staticmethod
        def reset_gate():
            return None

        @staticmethod
        def is_redirect_url(_url):
            return False

        def get_movie(self, slug):
            calls.append(slug)
            return FilmpalastMovie(
                title="Monster S04E01",
                url="https://serienstream.to/serie/monster-2022/staffel-4/episode-1",
                provider="serienstream",
                hosters=[HosterInfo("Direct", "https://cdn.invalid/lizzie.m3u8")],
            )

    monkeypatch.setattr(server, "get_sto_scraper", lambda: FakeSto())
    item = {"slug": requested_slug, "movie": placeholder}

    assert server._probe_serienstream_once(item)
    assert calls == [source_slug]
    assert item["probe_verified_monster_episode"] is True
    assert server.state.fp_movies[requested_slug].hosters


def test_successful_monster_probe_resets_escalated_provider_failures(monkeypatch):
    requested_slug = "monster-tmdb:299939-s01e01"
    item = {
        "slug": requested_slug,
        "movie": FilmpalastMovie(
            title="Monster: The Lizzie Borden Story S01E01",
            url=requested_slug,
            provider="serienstream",
            hosters=[],
        ),
    }
    server.state.provider_health.mark_blocked("serienstream", "probe_failed", "one")
    server.state.provider_health.mark_blocked("serienstream", "probe_failed", "two")
    assert server.state.provider_health.status("serienstream")["failure_count"] == 2
    assert server.state.provider_health.begin_probe("serienstream", force=True)

    def successful_probe(current):
        current["probe_verified_monster_episode"] = True
        return True

    monkeypatch.setattr(server, "_probe_serienstream_once", successful_probe)
    monkeypatch.setattr(server, "_resume_waiting_provider_jobs", lambda *_args: None)

    server._execute_provider_probe(item)

    status = server.state.provider_health.status("serienstream")
    assert status["state"] == "healthy"
    assert status["failure_count"] == 0


def test_successful_probe_reuses_resolved_url(monkeypatch):
    slug = "serienstream:exact-show-s02e04"
    movie = FilmpalastMovie(
        title="Exact Show S02E04",
        url="https://serienstream.to/episode",
        provider="serienstream",
        hosters=[HosterInfo("VOE", "https://serienstream.to/r?t=one")],
    )
    calls = {"count": 0}
    scraper = SimpleNamespace(
        reset_gate=lambda: None,
        is_redirect_url=server.SerienstreamScraper.is_redirect_url,
        resolve_play_url=lambda *_args, **_kwargs: (
            calls.__setitem__("count", calls["count"] + 1) or "https://voe.invalid/e/one"
        ),
        last_block_reason="",
    )
    monkeypatch.setattr(server, "get_sto_scraper", lambda: scraper)
    item = {"slug": slug, "movie": movie}
    assert server._probe_serienstream_once(item)
    assert calls["count"] == 1
    assert movie.hosters[0].url == "https://serienstream.to/r?t=one"
    assert server.state.resolved_link_cache.get(movie.hosters[0].url) == (
        "https://voe.invalid/e/one"
    )


def test_cached_redirect_works_during_provider_cooldown(monkeypatch):
    redirect = "https://serienstream.to/r?t=one"
    target = "https://hoster.invalid/embed/one"
    movie = FilmpalastMovie(
        title="Exact Show S02E04",
        url="https://serienstream.to/episode",
        provider="serienstream",
        hosters=[HosterInfo("Generic", redirect)],
    )
    server.state.resolved_link_cache.put(redirect, target)
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    monkeypatch.setattr(
        server,
        "get_sto_scraper",
        lambda: (_ for _ in ()).throw(AssertionError("SerienStream requested")),
    )
    monkeypatch.setattr(server, "probe_stream_url", lambda *_args, **_kwargs: (True, "ok"))
    result = server._extract_from_movie(movie, set())
    assert result.stream_info == (target, "web")
    assert result.resolved_from_cache
    assert result.gated


def test_dead_cached_redirect_is_invalidated_for_a_fresh_provider_probe(monkeypatch):
    redirect = "https://serienstream.to/r?t=stale"
    target = "https://hoster.invalid/embed/stale"
    movie = FilmpalastMovie(
        title="Exact Show S02E04",
        url="https://serienstream.to/episode",
        provider="serienstream",
        hosters=[HosterInfo("Generic", redirect, "Deutsch")],
    )
    server.state.content_languages = {"de"}
    server.state.resolved_link_cache.put(redirect, target)
    monkeypatch.setattr(
        server,
        "get_sto_scraper",
        lambda: (_ for _ in ()).throw(AssertionError("cached redirect only")),
    )
    monkeypatch.setattr(server, "probe_stream_url", lambda *_args, **_kwargs: (False, "404"))

    result = server._extract_from_movie(movie, set())

    assert result.stream_info is None
    assert result.gated
    assert server.state.resolved_link_cache.get(redirect) is None


def test_redirect_is_resolved_once_then_reused(monkeypatch):
    redirect = "https://serienstream.to/r?t=once"
    target = "https://hoster.invalid/embed/once"
    movie = FilmpalastMovie(
        title="Exact Show S02E05",
        url="https://serienstream.to/episode-5",
        provider="serienstream",
        hosters=[HosterInfo("Generic", redirect)],
    )
    calls = {"count": 0}
    scraper = SimpleNamespace(
        gated=False,
        last_block_reason="",
        resolve_play_url=lambda *_args, **_kwargs: (
            calls.__setitem__("count", calls["count"] + 1) or target
        ),
    )
    monkeypatch.setattr(server, "get_sto_scraper", lambda: scraper)
    monkeypatch.setattr(server, "probe_stream_url", lambda *_args, **_kwargs: (True, "ok"))
    first = server._extract_from_movie(movie, set())
    second = server._extract_from_movie(movie, set())
    assert first.stream_info == second.stream_info == (target, "web")
    assert not first.resolved_from_cache
    assert second.resolved_from_cache
    assert calls["count"] == 1


def test_parallel_redirect_attempts_share_one_resolution(monkeypatch):
    redirect = "https://serienstream.to/r?t=parallel"
    target = "https://hoster.invalid/embed/parallel"
    movie = FilmpalastMovie(
        title="Exact Show S02E06",
        url="https://serienstream.to/episode-6",
        provider="serienstream",
        hosters=[HosterInfo("Generic", redirect)],
    )
    calls = {"count": 0}
    scraper = SimpleNamespace(
        gated=False,
        last_block_reason="",
        resolve_play_url=lambda *_args, **_kwargs: (
            calls.__setitem__("count", calls["count"] + 1) or target
        ),
    )
    original_get = server.state.resolved_link_cache.get
    first_reads = threading.local()
    both_started = threading.Barrier(2)

    def synchronized_get(url):
        count = getattr(first_reads, "count", 0)
        first_reads.count = count + 1
        if count == 0:
            both_started.wait(timeout=2)
        return original_get(url)

    monkeypatch.setattr(server.state.resolved_link_cache, "get", synchronized_get)
    monkeypatch.setattr(server, "get_sto_scraper", lambda: scraper)
    monkeypatch.setattr(server, "probe_stream_url", lambda *_args, **_kwargs: (True, "ok"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: server._extract_from_movie(movie, set()), range(2)))

    assert [result.stream_info for result in results] == [(target, "web")] * 2
    assert calls["count"] == 1


def test_manual_retry_rejects_parallel_probe():
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    assert server.state.provider_health.begin_probe("serienstream", force=True)
    with pytest.raises(server.HTTPException) as error:
        asyncio.run(server.api_serienstream_retry())
    assert error.value.status_code == 409


def test_successful_fallback_is_enqueued_normally(monkeypatch, tmp_path):
    slug = "serienstream:exact-show-s02e04"
    primary = episode_movie("serienstream", slug, hosters=False)
    fallback = episode_movie("filmpalast", "fallback-s02e04")
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    monkeypatch.setattr(server, "find_episode_fallbacks", lambda *_args, **_kwargs: [fallback])
    def extract(movie, *_args, **_kwargs):
        return SimpleNamespace(
            stream_info=("https://cdn.invalid/video.m3u8", "hls") if movie.provider == "filmpalast" else None,
            gated=movie.provider == "serienstream",
            provider=movie.provider,
            content_language="de",
            hoster_used="Direct",
            hoster_url_used="https://cdn.invalid/video.m3u8",
            source_hoster_url="https://cdn.invalid/video.m3u8",
            referer=movie.url,
            origin="https://cdn.invalid",
            quality="HD",
        )

    monkeypatch.setattr(server, "_extract_from_movie", extract)
    enqueued = []
    monkeypatch.setattr(server, "_enqueue_hoster_attempt", lambda **kwargs: enqueued.append(kwargs["movie"]) or True)
    queued = server.run_download_queue([(primary, slug)], tmp_path, start_queue=False)
    assert queued == {slug}
    assert enqueued[0].provider == "filmpalast"
    assert slug not in server.state.provider_waiting_jobs


def test_empty_prepared_episode_fallbacks_do_not_suppress_live_moflix_search(
    monkeypatch, tmp_path,
):
    slug = "serienstream:exact-show-s02e04"
    primary = episode_movie("serienstream", slug, hosters=False)
    moflix = episode_movie("moflix", "exact-show-s02e04")
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    searches = []

    def find(*_args, **_kwargs):
        searches.append((_args, _kwargs))
        return [moflix]

    monkeypatch.setattr(server, "find_episode_fallbacks", find)

    def extract(movie, *_args, **_kwargs):
        return SimpleNamespace(
            stream_info=("https://cdn.invalid/video.m3u8", "hls")
            if movie.provider == "moflix" else None,
            gated=movie.provider == "serienstream",
            provider=movie.provider,
            content_language="de",
            hoster_used="Direct",
            hoster_url_used="https://cdn.invalid/video.m3u8",
            source_hoster_url="https://cdn.invalid/video.m3u8",
            referer=movie.url,
            origin="https://cdn.invalid",
            quality="HD",
        )

    monkeypatch.setattr(server, "_extract_from_movie", extract)
    enqueued = []
    monkeypatch.setattr(
        server, "_enqueue_hoster_attempt",
        lambda **kwargs: enqueued.append(kwargs["movie"]) or True,
    )
    queued = server.run_download_queue(
        [(primary, slug)], tmp_path, movie_fallbacks={slug: []}, start_queue=False,
    )
    assert queued == {slug}
    assert len(searches) == 1
    assert enqueued[0].provider == "moflix"

def test_blocked_serienstream_uses_exact_kinoking_episode(monkeypatch, tmp_path):
    slug = "serienstream:exact-show-s02e04"
    primary = episode_movie("serienstream", slug, hosters=False)
    fallback = episode_movie("kinoking", "kinoking:123-s02e04")
    result = FilmpalastSeriesResult(
        "Exact Show", "kinoking:123", "kinoking:123",
        "https://kinoking.cc/series.php?id=123", tmdb_id="777",
    )
    series = FilmpalastSeries(
        "Exact Show", "kinoking:123", result.sample_url,
        seasons={2: [SeriesEpisode(2, 4, "kinoking:123-s02e04", result.sample_url)]},
    )
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    monkeypatch.setattr(server, "provider_priority", lambda _kind: ["serienstream", "flixitv", "kinoking"])
    monkeypatch.setattr(server, "_episode_fallback_aliases", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    monkeypatch.setattr(server, "_search_series_for_provider", lambda provider, _title: [result] if provider == "kinoking" else [])
    monkeypatch.setattr(server, "_load_series_for_provider", lambda provider, _value: series if provider == "kinoking" else None)
    monkeypatch.setattr(server, "load_movie_for_slug", lambda value: fallback if value == "kinoking:123-s02e04" else None)
    monkeypatch.setattr(server, "_extract_from_movie", lambda movie, *_args, **_kwargs: SimpleNamespace(
        stream_info=("https://cdn.invalid/video.m3u8", "hls") if movie.provider == "kinoking" else None,
        gated=movie.provider == "serienstream", provider=movie.provider,
        content_language="de", hoster_used="VOE", hoster_url_used="https://cdn.invalid/video.m3u8",
        source_hoster_url="https://cdn.invalid/video.m3u8", referer=movie.url,
        origin="https://cdn.invalid", quality="HD",
    ))
    enqueued = []
    monkeypatch.setattr(server, "_enqueue_hoster_attempt", lambda **kwargs: enqueued.append(kwargs["movie"]) or True)
    assert server.run_download_queue([(primary, slug)], tmp_path, start_queue=False) == {slug}
    assert [movie.provider for movie in enqueued] == ["kinoking"]
    assert slug not in server.state.provider_waiting_jobs


def test_kinoking_tmdb_mismatch_is_not_used(monkeypatch):
    with server.state.watchlist_lock:
        server.state.watchlist = [{"base_slug": "x", "tmdb_id": "777", "title": "Exact Show"}]
    result = FilmpalastSeriesResult(
        "Exact Show", "kinoking:123", "kinoking:123",
        "https://kinoking.cc/series.php?id=123", tmdb_id="778",
    )
    monkeypatch.setattr(server, "_search_series_for_provider", lambda *_args: [result])
    monkeypatch.setattr(server, "_load_series_for_provider", lambda *_args: (_ for _ in ()).throw(AssertionError("wrong TMDB loaded")))
    assert server._fallback_get_series("kinoking", "Exact Show", tmdb_id="777") is None

def test_blocked_serienstream_new_providers_without_match_keeps_job_waiting(monkeypatch, tmp_path):
    slug = "serienstream:exact-show-s02e04"
    primary = episode_movie("serienstream", slug, hosters=False)
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    monkeypatch.setattr(server, "provider_priority", lambda _kind: ["serienstream", "flixitv", "kinoking"])
    monkeypatch.setattr(server, "_episode_fallback_aliases", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    monkeypatch.setattr(server, "_search_series_for_provider", lambda *_args: [])
    monkeypatch.setattr(server, "_extract_from_movie", lambda movie, *_args, **_kwargs: SimpleNamespace(
        stream_info=None, gated=True, provider=movie.provider, content_language="de",
    ))
    assert server.run_download_queue([(primary, slug)], tmp_path, start_queue=False) == {slug}
    assert slug in server.state.provider_waiting_jobs
    assert slug in server.state.picked

def test_flixitv_hubu_direct_source_uses_hubu_referer(monkeypatch):
    movie = FilmpalastMovie(
        title="Exact Show S01E03", url="https://flixitv-stream.eu/watch/?v=abc",
        provider="flixitv", content_language="de",
        hosters=[HosterInfo("Hubu", "https://ww3.hubu.cloud/abc/episode.mp4?download_token=x", "Deutsch")],
    )
    monkeypatch.setattr(server, "probe_stream_url", lambda *_args, **_kwargs: (True, "ok"))
    result = server._extract_from_movie(movie, set())
    assert result.stream_info == (movie.hosters[0].url, "web")
    assert result.referer == "https://hubu.cloud/"


@pytest.mark.parametrize("fallback_language,expected_reason", [("en", "language_unavailable"), ("de", "source_unavailable")])
def test_existing_de_job_distinguishes_wrong_audio_from_broken_matching_source(monkeypatch, tmp_path, fallback_language, expected_reason):
    slug = "serienstream:american-horror-story-s13e03"
    primary = episode_movie("serienstream", slug)
    primary.hosters = [HosterInfo("VOE", "https://example.test/en", "en")]
    fallback = episode_movie("moflix", "moflix:ahs-s13e03")
    fallback.hosters = [HosterInfo("VOE", "https://example.test/fallback", fallback_language)]
    job = new_job(slug, job_id="legacy-de")
    job["content_language"] = "de"
    job["source_retry_count"] = 8
    server.state.queue_jobs[job["job_id"]] = job
    server.state.queue_job_by_slug[slug] = job["job_id"]
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    monkeypatch.setattr(server, "provider_priority", lambda _kind: ["serienstream", "moflix"])
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    monkeypatch.setattr(server, "find_episode_fallbacks", lambda *_args, **_kwargs: [fallback])
    monkeypatch.setattr(server, "_extract_from_movie", lambda *_args, **_kwargs: SimpleNamespace(stream_info=None, gated=False))
    monkeypatch.setattr(server.time, "time", lambda: 1000.0)
    assert server.run_download_queue([(primary, slug)], tmp_path, start_queue=False) == {slug}
    logical = server.state.queue_jobs["legacy-de"]
    assert logical["wait_reason"] == expected_reason
    assert logical["content_language"] == "de"
    assert logical["language_checked_at"] == 1000.0
    assert server.state.done_jobs == 0
    if expected_reason == "language_unavailable":
        assert logical["next_retry_at"] == 1000.0 + server.SOURCE_RETRY_MAX_SECONDS
        assert logical["source_retry_count"] == 9
        assert "DE" in logical["error"]
        primary.content_language = "en"
        server.state.fp_movies[slug] = primary
        item = server.build_queue_payload()["groups"][0]["items"][0]
        assert item["content_language"] == "de"
        assert item["hoster_label"] == "Keine passende Sprachspur"


def test_german_fallback_remains_downloadable_for_english_only_primary(monkeypatch, tmp_path):
    slug = "serienstream:american-horror-story-s13e06"
    primary = episode_movie("serienstream", slug)
    primary.hosters = [HosterInfo("VOE", "https://example.test/en", "en")]
    fallback = episode_movie("moflix", "moflix:ahs-s13e06")
    fallback.hosters = [HosterInfo("VOE", "https://example.test/de", "de")]
    job = new_job(slug, job_id="fallback-de")
    job["content_language"] = "de"
    server.state.queue_jobs[job["job_id"]] = job
    server.state.queue_job_by_slug[slug] = job["job_id"]
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    monkeypatch.setattr(server, "provider_priority", lambda _kind: ["serienstream", "moflix"])
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    monkeypatch.setattr(server, "find_episode_fallbacks", lambda *_args, **_kwargs: [fallback])
    monkeypatch.setattr(server, "_extract_from_movie", lambda movie, *_args, **_kwargs: SimpleNamespace(
        stream_info=("https://example.test/de.m3u8", "hls") if movie is fallback else None, gated=False))
    enqueued = []
    monkeypatch.setattr(server, "_enqueue_hoster_attempt", lambda **kwargs: enqueued.append(kwargs["movie"]) or True)
    assert server.run_download_queue([(primary, slug)], tmp_path, start_queue=False) == {slug}
    assert enqueued == [fallback]
    assert fallback._required_content_language == "de"
    assert slug not in server.state.provider_waiting_jobs



def test_language_retry_reloads_tracks_and_accepts_new_german_audio(monkeypatch, tmp_path):
    slug = "serienstream:american-horror-story-s13e03"
    old = episode_movie("serienstream", slug)
    old.hosters = [HosterInfo("VOE", "https://example.test/en", "en")]
    refreshed = episode_movie("serienstream", slug)
    refreshed.hosters = [HosterInfo("VOE", "https://example.test/de", "de")]
    job = new_job(slug, job_id="language-retry")
    job.update(content_language="de", wait_reason="language_unavailable", language_checked_at=1)
    server.state.queue_jobs[job["job_id"]] = job
    server.state.queue_job_by_slug[slug] = job["job_id"]
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    monkeypatch.setattr(server, "provider_priority", lambda _kind: ["serienstream"])
    monkeypatch.setattr(server, "_content_already_available", lambda *_args: (False, ""))
    loads = []
    monkeypatch.setattr(server, "load_movie_for_slug", lambda value: loads.append(value) or refreshed)
    monkeypatch.setattr(server, "_extract_from_movie", lambda movie, *_args, **_kwargs: SimpleNamespace(
        stream_info=("https://example.test/de.m3u8", "hls") if movie is refreshed else None, gated=False))
    enqueued = []
    monkeypatch.setattr(server, "_enqueue_hoster_attempt", lambda **kwargs: enqueued.append(kwargs["movie"]) or True)
    assert server.run_download_queue([(old, slug)], tmp_path, start_queue=False) == {slug}
    assert loads == [slug]
    assert enqueued == [refreshed]
    assert refreshed._required_content_language == "de"


def test_overlapping_episode_probes_share_one_provider_series_catalog_lookup(monkeypatch):
    started, release = threading.Event(), threading.Event()
    calls = []
    series = FilmpalastSeries(title="Exact Show", base_slug="filmpalast:exact-show", url="https://catalog.test/show",
        seasons={1: [SeriesEpisode(1, 1, "filmpalast:exact-show-s01e01", "https://catalog.test/episode")]})
    def search(provider, title):
        calls.append((provider, title))
        started.set()
        release.wait(2)
        return [SimpleNamespace(title="Exact Show", sample_slug="filmpalast:exact-show-s01e01")]
    monkeypatch.setattr(server, "_search_series_for_provider", search)
    monkeypatch.setattr(server, "_load_series_for_provider", lambda *args: series)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(server._fallback_get_series, "filmpalast", "Exact Show")
        try:
            assert started.wait(1)
            second = pool.submit(server._fallback_get_series, "filmpalast", "Exact Show")
            release.set()
            assert first.result(timeout=2) is series
            assert second.result(timeout=2) is series
            assert calls == [("filmpalast", "Exact Show")]
        finally:
            release.set()


def test_source_retries_yield_to_foreground_and_take_one_due_job(monkeypatch, tmp_path):
    waiting = server.state.provider_waiting_jobs
    now = server.time.time()
    for episode, deadline in ((1, now - 30), (2, now - 60), (3, now + 600)):
        slug = f"serienstream:fairness-show-s01e{episode:02d}"
        movie = episode_movie("serienstream", slug)
        job = new_job(slug)
        server.state.queue_jobs[job["job_id"]] = job
        server.state.queue_job_by_slug[slug] = job["job_id"]
        server.state.picked.add(slug)
        server.state.counted_queue_slugs.add(slug)
        waiting[slug] = {
            "movie": movie, "slug": slug, "out_root": tmp_path,
            "movie_fallbacks": None, "next_retry_at": deadline,
        }

    pending = [SimpleNamespace(is_preparation_job=True)]
    monkeypatch.setattr(server.state.dl_queue, "pending_jobs", lambda: list(pending))
    calls = []

    def prepare(jobs, *_args, fallback_only, **_kwargs):
        slug = jobs[0][1]
        assert slug in server.state.preparing_queue_slugs
        assert fallback_only is False
        calls.append(slug)
        return {slug}

    monkeypatch.setattr(server, "run_download_queue", prepare)
    assert server._resume_waiting_provider_jobs() is False
    assert len(waiting) == 3
    pending.clear()

    assert server._resume_waiting_provider_jobs() is True
    assert calls == ["serienstream:fairness-show-s01e02"]
    assert len(waiting) == 2
    assert not server.state.preparing_queue_slugs
    assert not server.state.queue_prepare_lock.locked()


@pytest.mark.parametrize("wait_reason,next_retry_at", [
    ("source_unavailable", 100_000.0),
    ("provider_gate", 100_090.0),
])
def test_restore_starts_source_retries_while_another_job_is_unresolved(
    monkeypatch, tmp_path, wait_reason, next_retry_at,
):
    waiting_slug = "serienstream:restore-show-s01e01"
    blocked_slug = "serienstream:restore-show-s01e02"
    for slug in (waiting_slug, blocked_slug):
        job = new_job(slug)
        if slug == waiting_slug:
            job.update(status="waiting_provider", wait_reason=wait_reason, next_retry_at=150_000.0,
                       language_checked_at=99_000.0, source_retry_count=9, source_retry_started_at=1000.0)
        server.state.queue_jobs[job["job_id"]] = job
        server.state.queue_job_by_slug[slug] = job["job_id"]
        server.state.picked.add(slug)
    monkeypatch.setattr(server, "_episode_placeholder", lambda slug: episode_movie("serienstream", slug))
    monkeypatch.setattr(server, "_content_already_available", lambda _movie, slug: (
        (True, "blocked") if slug == blocked_slug else (False, "")
    ))
    monkeypatch.setattr(server, "_is_jellyfin_safety_block", lambda reason: reason == "blocked")
    monkeypatch.setattr(server.state, "provider_retry_wake_event", threading.Event())
    monkeypatch.setattr(server.state, "save_path", str(tmp_path))
    starts, logs = [], []
    monkeypatch.setattr(server, "_ensure_provider_retry_worker",
                        lambda: starts.append(list(server.state.provider_waiting_jobs)))

    def next_pass(seconds):
        assert seconds == 60
        assert starts == [[waiting_slug]], logs
        assert server.state.provider_retry_wake_event.is_set()
        server.state.picked.discard(blocked_slug)

    from api import api_queue_router
    monkeypatch.setattr(server.appconfig, "SERIES_FALLBACK_RETRY_SECONDS", 90)
    monkeypatch.setattr(api_queue_router, "log", lambda *details: logs.append(details))
    monkeypatch.setattr(api_queue_router, "time", SimpleNamespace(sleep=next_pass, time=lambda: 100_000.0))
    api_queue_router.restore_persisted_queue()
    assert server.state.provider_waiting_jobs[waiting_slug]["next_retry_at"] == next_retry_at


@pytest.mark.parametrize("provider,slug,title,tmdb_id", [
    ("serienstream", "serienstream:ritus-s01e06", "Ritus", 341774),
    ("vidrift", "vidrift:243360-s1e6", "Ludwig - Mörderische Rätsel", 243360),
])
def test_queue_resolves_first_configured_huhu_by_tmdb_even_during_serienstream_pause(
    monkeypatch, tmp_path, provider, slug, title, tmdb_id,
):
    huhu_slug = f"huhu:{tmdb_id}:series-s01e06"
    huhu = episode_movie("huhu", huhu_slug, title=f"{title} S01E06")
    series = FilmpalastSeries(title, f"huhu:{tmdb_id}:tmdb", "https://huhu.to/item",
                             seasons={1: [SeriesEpisode(1, 6, huhu_slug, huhu.url)]})
    calls = []
    server.state.picked.add(slug)
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    server.state.fallback_provider_errors["huhu"] = (server.time.time() + 60, "Title search HTTP 500")
    def lookup(*_args, **_kwargs):
        assert provider == "serienstream", "an embed slug already carries an exact TMDB identity"
        return {"title": title, "tmdb_id": tmdb_id, "year": "2026"}

    monkeypatch.setattr(server, "get_tmdb_series", lookup)
    monkeypatch.setattr(server, "_episode_fallback_aliases", lambda *_args: ())
    order = ["huhu", "moflix", "vidrift", "serienstream"]
    monkeypatch.setattr(server, "provider_order", lambda _kind: order)
    monkeypatch.setattr(server, "provider_priority", lambda kind: order if kind == "series" else [])
    monkeypatch.setattr(server, "_search_series_for_provider", lambda *_: pytest.fail("unnecessary title search"))

    def load_series(provider, value):
        calls.append((provider, value))
        return series

    monkeypatch.setattr(server, "_load_series_for_provider", load_series)
    monkeypatch.setattr(server, "load_movie_for_slug", lambda value: huhu if value == huhu_slug else pytest.fail(value))
    monkeypatch.setattr(server, "_extract_from_movie", lambda candidate, *_args, **_kwargs:
                        SimpleNamespace(stream_info=("stream", "hls"), gated=False) if candidate is huhu else pytest.fail(candidate))
    monkeypatch.setattr(server, "_enqueue_hoster_attempt", lambda **kwargs: kwargs["movie"] is huhu)
    jobs = [(episode_movie(provider, slug, title=f"{title} S01E06", hosters=False), slug)]
    assert server.run_download_queue(jobs, tmp_path, start_queue=False) == {slug}
    assert calls == [("huhu", f"huhu:{tmdb_id}:tmdb")]


@pytest.mark.parametrize("title,year,expected", [
    ("Ritus", "2026", "341774"),
    ("Ritus", "2025", ""),
    ("Ritu", "2026", ""),
])
def test_huhu_tmdb_lookup_requires_exact_series_identity(title, year, expected):
    from features.episode_source_probe import huhu_series_tmdb_id

    def lookup(query, *, year):
        return {"title": "Ritus", "year": "2026", "tmdb_id": 341774}

    assert huhu_series_tmdb_id(title, year, lookup, str.casefold) == expected


def test_restored_vidrift_episode_keeps_title_for_filmpalast_fallback(monkeypatch, tmp_path):
    slug = "vidrift:243360-s1e4"
    title = "Ludwig - Mörderische Rätsel"
    job = new_job(slug, title=f"{title} S01E04")
    job.update(status="waiting_provider", content_language="de")
    server.state.queue_jobs[job["job_id"]] = job
    server.state.queue_job_by_slug[slug] = job["job_id"]
    server.state.picked.add(slug)
    monkeypatch.setattr(server, "_content_already_available", lambda *_: (False, ""))
    monkeypatch.setattr(server.state, "save_path", str(tmp_path))
    order = ["huhu", "filmpalast", "vidrift"]
    monkeypatch.setattr(server, "provider_order", lambda _kind: order)
    monkeypatch.setattr(server, "provider_priority", lambda kind: order if kind == "series" else [])
    requests = []

    def find(title, season, episode, **kwargs):
        source, = set(server.PROVIDER_CATALOG) - kwargs["excluded_providers"]
        requests.append((source, title, season, episode, kwargs["aliases"]))
        return [episode_movie(source, slug)] if source == "filmpalast" else []

    monkeypatch.setattr(server, "find_episode_fallbacks", find)

    def metadata(query, tmdb_id):
        assert (query, tmdb_id) == (title, "243360")
        return {"title": title, "original_title": "Ludwig"}

    monkeypatch.setattr(server, "get_tmdb_series", metadata)
    from application_services.download_queue import _episode_candidates
    from api.api_queue_router import restore_persisted_queue

    restore_persisted_queue()
    movie = server.state.provider_waiting_jobs[slug]["movie"]
    assert movie.title == f"{title} S01E04"
    candidates = _episode_candidates(movie, slug, (slug.rsplit("-", 1)[0], 1, 4), [], False, None, [False])
    assert next(candidates).provider == "filmpalast"
    assert requests == [(provider, title, 1, 4, ("Ludwig",)) for provider in order[:2]]


def test_gate_retries_alternatives_before_the_serienstream_probe(monkeypatch, tmp_path):
    slug = "serienstream:ritus-s01e06"
    server.state.picked.add(slug)
    server.state.counted_queue_slugs.add(slug)
    now = [1000.0]
    server.state.provider_health = ProviderHealth(
        tmp_path / "long-cooldown.json", initial_cooldown=900, maximum_cooldown=900, clock=lambda: now[0],
    )
    server.state.provider_health.mark_blocked("serienstream", "captcha_gate")
    monkeypatch.setattr(server.time, "time", lambda: now[0])
    monkeypatch.setattr(server.appconfig, "SERIES_FALLBACK_RETRY_SECONDS", 90)
    attempts = []
    monkeypatch.setattr(server, "run_download_queue", lambda *args, **kwargs: attempts.append(kwargs) or {slug})

    assert server._defer_provider_episode(episode_movie("serienstream", slug), slug, tmp_path)
    assert server.state.provider_waiting_jobs[slug]["next_retry_at"] == 1090
    assert server.state.provider_health.next_probe_at("serienstream") == 1900
    assert not server._retry_one_waiting_fallback()
    now[0] = 1090
    assert server._retry_one_waiting_fallback()
    assert attempts[0]["fallback_only"] is True


def test_episodes_are_prepared_in_season_episode_order(monkeypatch):
    slugs = ["serienstream:show-s01e03", "huhu:42:film", "serienstream:show-s01e01", "serienstream:show-s02e01",
             "serienstream:show-s01e02"]
    for slug in slugs:
        server.state.picked.add(slug)
        server.state.fp_movies[slug] = episode_movie("serienstream", slug, title=slug)
    monkeypatch.setattr(server, "queue_content_key", lambda slug, _movie=None: slug)
    monkeypatch.setattr(server, "cached_movie_source_fallbacks", lambda _slug: None)
    monkeypatch.setattr(server, "_record_download_taste", lambda *_a, **_k: None)
    prepared = []
    monkeypatch.setattr(server.state, "dl_queue", SimpleNamespace(
        active_count=lambda: 0, pending_count=lambda: 0, active_jobs=list,
        add=lambda job: prepared.append(job.jobs[0][1]), start=lambda: None,
    ))
    assert server._enqueue_automatic_downloads(slugs) == set(slugs)
    assert prepared == ["serienstream:show-s01e01", "serienstream:show-s01e02", "serienstream:show-s01e03",
                        "serienstream:show-s02e01", "huhu:42:film"]
