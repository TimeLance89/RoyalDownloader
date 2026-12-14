"""Just-in-time-Vorbereitung, FIFO-Reihenfolge und Tonspur-Fallback."""
import threading
import time
from types import SimpleNamespace

import pytest

import server
from core.queue_jobs import new_job
from media.downloader import DownloadQueue, preparation_allowed
from media.hoster_intel import HosterIntel
from providers.models import FilmpalastMovie, HosterInfo


class _BlockingJob:
    def __init__(self, *, preparation=False, host_group=""):
        self.is_preparation_job = preparation
        self.host_group = host_group
        self.queue_priority = 100
        self.started = threading.Event()
        self.release = threading.Event()

    def start(self):
        def run():
            self.started.set()
            self.release.wait(3)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def cancel(self):
        self.release.set()


def _wait_until(predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.mark.parametrize("active,pending,usable,expected", [
    (0, 0, False, True),   # alles frei
    (2, 0, False, True),   # Slots voll, Vorlauf frei
    (2, 1, False, False),  # Slots voll, Vorlauf belegt
    (1, 2, True, False),   # wartende Downloads können den freien Slot nutzen
    (1, 2, False, True),   # freier Slot, aber Host-Limit blockiert alle Wartenden
])
def test_preparation_allowed(active, pending, usable, expected):
    assert preparation_allowed(2, active, pending, usable) is expected


def test_preparation_waits_until_download_capacity_frees():
    queue = DownloadQueue(max_parallel=1, max_preparations=1, per_host_limit=1)
    running = _BlockingJob(host_group="one.invalid")
    waiting = _BlockingJob(host_group="two.invalid")
    preparation = _BlockingJob(preparation=True, host_group="__series_preparation__")
    queue.add(running)
    try:
        queue.start()
        assert _wait_until(running.started.is_set)
        queue.add(waiting)
        queue.add(preparation)
        assert not queue.preparation_capacity()
        assert not preparation.started.wait(0.4)
        running.release.set()
        assert _wait_until(waiting.started.is_set)
        assert _wait_until(preparation.started.is_set)
    finally:
        for job in (running, waiting, preparation):
            job.release.set()
        assert _wait_until(lambda: queue.active_count() == 0)


@pytest.fixture
def episode_job(monkeypatch, tmp_path):
    from application_services import storage_autopilot_runtime

    server.state.hoster_intel = HosterIntel(tmp_path / "hoster-intel.json")
    for collection in (server.state.picked, server.state.queue_jobs, server.state.queue_job_by_slug):
        collection.clear()
    slug = "moflix:123:exact-show-s02e04"
    stored = new_job(slug)
    server.state.queue_jobs[stored["job_id"]] = stored
    server.state.queue_job_by_slug[slug] = stored["job_id"]
    server.state.picked.add(slug)
    queued = []
    monkeypatch.setattr(server.state, "dl_queue", SimpleNamespace(
        add=lambda job: queued.append(("add", job)),
        add_front=lambda job: queued.append(("front", job)),
    ))
    monkeypatch.setattr(storage_autopilot_runtime, "place_download", lambda job, path, **_: path)
    monkeypatch.setattr(server, "broadcast", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_persist_queue_state", lambda: None)
    movie = FilmpalastMovie(
        title="Exact Show S02E04", url=f"https://moflix.invalid/{slug}", provider="moflix",
        hosters=[HosterInfo("VOE", "https://voe.invalid/a"), HosterInfo("Vidoza", "https://vidoza.invalid/b")],
    )
    return slug, movie, queued


def _result(url):
    result = server._HosterResult()
    result.stream_info = (url, "mp4")
    result.hoster_used = "Hoster"
    result.source_hoster_url = url
    result.hoster_url_used = url
    return result


def test_first_attempt_queues_at_the_end_follow_up_at_the_front(episode_job, tmp_path):
    slug, movie, queued = episode_job
    target = tmp_path / "episode.mp4"
    assert server._enqueue_hoster_attempt(
        movie, slug, target, _result("https://cdn.invalid/1.mp4"), set(), set(), [], [movie], 0, [True], set(),
    )
    assert queued[-1][0] == "add"
    assert server._enqueue_hoster_attempt(
        movie, slug, target, _result("https://cdn.invalid/2.mp4"), set(), set(), ["VOE: kaputt"], [movie], 0, [True], set(),
    )
    assert queued[-1][0] == "front"


def test_wrong_audio_switches_to_next_source(episode_job, monkeypatch, tmp_path):
    slug, movie, queued = episode_job
    finished = []
    monkeypatch.setattr(server, "on_job_done", lambda ok, msg, *a, **k: finished.append((ok, msg)) or True)
    extracted = []

    def extract(candidate, unsupported, excluded_hoster_urls=None, barren_hoster_urls=None):
        extracted.append(set(excluded_hoster_urls or ()))
        return _result("https://cdn.invalid/german.mp4")

    monkeypatch.setattr(server, "_extract_from_movie", extract)
    assert server._enqueue_hoster_attempt(
        movie, slug, tmp_path / "episode.mp4", _result("https://cdn.invalid/english.mp4"),
        set(), set(), [], [movie], 0, [True], set(),
    )
    first = queued[-1][1]
    first.failure_kind = "audio_language_mismatch"
    first.on_done(False, "Deutsche Tonspur nicht bestätigt.")
    assert finished == []
    # Kein frisches Auflösen desselben Links, sondern direkt die nächste Quelle.
    assert extracted == [{"https://cdn.invalid/english.mp4"}]
    assert queued[-1][1].stream_url == "https://cdn.invalid/german.mp4"
