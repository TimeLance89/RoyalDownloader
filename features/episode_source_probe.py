"""Shared, bounded background episode searches across enabled series sources."""
import hashlib
import threading
import time
from concurrent.futures import wait
from urllib.parse import parse_qsl, urlsplit

from features.episode_probe_scheduler import ProviderProbeScheduler
from providers.catalog import PROVIDER_CATALOG

# Serialize a provider's catalog miss so overlapping episodes share its cache.
catalog_probe_locks = {provider: threading.RLock() for provider in PROVIDER_CATALOG}


def episode_source_providers(series_providers, anime_providers):
    """Keep the configured order among alternatives; use SerienStream last."""
    providers = dict.fromkeys([
        *series_providers,
        *(provider for provider in anime_providers if provider == "aniworld"),
    ])
    return tuple(sorted(providers, key=lambda provider: provider == "serienstream"))


def huhu_series_tmdb_id(title, year, lookup, normalize):
    """Resolve a series by exact TMDB identity before searching Huhu by title."""
    try:
        metadata = lookup(title, year=year) or {}
    except Exception:  # noqa: BLE001 - Huhu's title search remains available
        return ""
    normalized_title = normalize(title)
    if not normalized_title or normalized_title not in {
        normalize(str(metadata.get(field) or "")) for field in ("title", "original_title")
    }:
        return ""
    if year and str(metadata.get("year") or "") != str(year):
        return ""
    identity = str(metadata.get("tmdb_id") or "").strip()
    return identity if identity.isascii() and identity.isdecimal() and identity.lstrip("0") else ""


def episode_source_fingerprint(movie, hoster):
    """Keep a stable hoster identity without persisting URLs or signed queries."""
    try:
        url = urlsplit(hoster.url)
        if url.scheme not in {"http", "https"} or not url.hostname:
            return ""
    except ValueError:
        return ""
    ids = sorted((key, value) for key, value in parse_qsl(url.query)
                 if key.casefold() in {"id", "v", "video", "file"})
    key = (movie.provider or "", hoster.name.casefold(), url.hostname, url.path, ids)
    return hashlib.sha256(repr(key).encode()).hexdigest()[:32]


def episode_source_fingerprints(movies):
    return {
        identity for movie in movies for hoster in movie.hosters
        if (identity := episode_source_fingerprint(movie, hoster))
    }


class EpisodeSourceProbes:
    def __init__(self, *, workers=4, ttl=60, capacity=32):
        self._pool = ProviderProbeScheduler(workers, "episode-sources")
        self._lock = threading.Lock()
        self._entries = {}
        self._ttl = ttl
        self._capacity = capacity

    def search(self, key, providers, lookup, *, timeout=6, on_jobs=None, retry_unmatched=None):
        now = time.monotonic()
        with self._lock:
            for old_key, (created, futures) in list(self._entries.items()):
                if all(future.done() for future in futures.values()) and now - max((getattr(future, "probe_finished_at", created) for future in futures.values()), default=created) >= self._ttl:
                    del self._entries[old_key]
            entry = self._entries.get(key)
            if entry is None:
                if len(self._entries) >= self._capacity:
                    completed = next((k for k, (_, jobs) in self._entries.items() if all(f.done() for f in jobs.values())), None)
                    if completed is None:
                        return [], True
                    del self._entries[completed]
                futures = {provider: self._pool.submit(provider, lambda provider=provider: lookup(provider)) for provider in providers}
                self._entries[key] = (now, futures)
            else:
                futures = entry[1]
                if now - entry[0] >= (1 if retry_unmatched else 5):
                    failed = [provider for provider, future in futures.items() if future.done() and (future.exception() is not None
                        or (retry_unmatched is not None and not retry_unmatched(future.result())))]
                    if failed:
                        futures = dict(futures)
                        for provider in failed:
                            futures[provider] = self._pool.submit(provider, lambda provider=provider: lookup(provider))
                        self._entries[key] = (now, futures)
        if on_jobs is not None:
            on_jobs(futures)
        if futures:
            wait(futures.values(), timeout=max(0, timeout))
        sources, seen, pending = [], set(), False
        for provider in providers:
            future = futures.get(provider)
            if future is None or not future.done():
                pending = True
                continue
            try:
                found = future.result()
            except Exception:  # noqa: BLE001 -- independent provider boundary
                # A provider failure remains retryable and does not erase hits.
                pending = True
                continue
            for source in found:
                if source.url not in seen:
                    seen.add(source.url)
                    sources.append(source)
        return sources, pending

    def close(self):
        self._pool.close()


episode_source_probes = EpisodeSourceProbes()
