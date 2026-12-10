"""Film- und Serienadapter fuer die oeffentlichen JSON-Endpunkte von huhu.to.

Die API ordnet Inhalte ueber TMDB-IDs zu und liefert bei Serien Quellen fuer
eine exakt angegebene Staffel/Episode. Schutz- und Rate-Limit-Antworten werden
nur erkannt und an den Aufrufer weitergereicht; es gibt keinen Browser- oder
CAPTCHA-Fallback.
"""

from __future__ import annotations

from providers.sentinel_runtime import monitor_adapter

import re
import time
from typing import Callable, Dict, List, Optional
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from curl_cffi.requests.exceptions import HTTPError

from core import egress_curl as cr
from providers.models import (
    FilmpalastMovie,
    FilmpalastSearchResult,
    FilmpalastSeries,
    FilmpalastSeriesResult,
    HosterInfo,
    SeriesEpisode,
    parse_episode_slug,
)
from media.session_manager import ProviderBlockedError
from media.rejected_episode_audio import huhu_audio_rejected
from providers.catalog import normalize_content_language


BASE_URL = "https://huhu.to"
SOURCE_PREFIX = "huhu:"
MOVIE_SOURCE_PREFIX = "huhu-movie:"
_BLOCK_MARKERS = (
    "captcha", "turnstile", "cf-chl", "cloudflare", "just a moment",
    "checking your browser", "too many requests",
)


@monitor_adapter("huhu")
class HuhuScraper:
    def __init__(self, progress_cb: Optional[Callable[[str], None]] = None):
        self._log = progress_cb or (lambda _message: None)
        self.session = cr.Session(impersonate="chrome136")

    def search(self, query: str) -> List[FilmpalastSearchResult]:
        query = " ".join(str(query or "").split()).strip()
        if not query:
            return []
        self._log(f"Huhu Film-Suche: {query}")
        data = self._catalog("movie", query)
        return [
            result
            for item in data.get("items", [])
            if isinstance(item, dict) and item.get("type") == "movie"
            for result in [self._movie_result(item)]
            if result is not None
        ]

    def list_movies(
        self, category: str = "new", page: int = 1,
    ) -> List[FilmpalastSearchResult]:
        if page != 1:
            return []
        data = self._catalog("movie", "")
        return [
            result
            for item in data.get("items", [])
            if isinstance(item, dict) and item.get("type") == "movie"
            for result in [self._movie_result(item)]
            if result is not None
        ]

    def list_genres(self) -> List[str]:
        return []

    def list_by_genre(
        self, genre: str, page: int = 1,
    ) -> List[FilmpalastSearchResult]:
        # Der Huhu-Client uebergibt derzeit keinen Genre-Filter an seine API.
        # Lieber keine unpassenden Treffer als einen scheinbar gefilterten
        # TMDB-Katalog auszugeben.
        return []

    def search_series(self, query: str) -> List[FilmpalastSeriesResult]:
        query = " ".join(str(query or "").split()).strip()
        if not query:
            return []
        self._log(f"Huhu Serien-Suche: {query}")
        try:
            data = self._catalog("series", query)
        except HTTPError as exc:
            if not 500 <= getattr(exc.response, "status_code", 0) < 600:
                raise
            return self._search_exact_series_via_tmdb(query)
        results = [
            self._series_result(item)
            for item in data.get("items", [])
            if isinstance(item, dict) and item.get("type") == "series"
        ]
        return [result for result in results if result is not None]

    def _search_exact_series_via_tmdb(self, query: str) -> List[FilmpalastSeriesResult]:
        deadline = time.monotonic() + 9
        response = self.session.get(
            "https://www.themoviedb.org/search/tv", params={"query": query}, timeout=4,
        )
        response.raise_for_status()
        exact = query.casefold()
        ids = {}
        for link in BeautifulSoup(response.text, "html.parser").select("a[href^='/tv/']"):
            path = re.fullmatch(r"/tv/([1-9][0-9]*)(?:-[^/?#]+)?", str(link.get("href") or ""))
            if path and " ".join(link.stripped_strings).casefold() == exact:
                ids[path.group(1)] = None
        results = []
        for tmdb_id in list(ids)[:3]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                item = self._series_item(tmdb_id, timeout=min(remaining, 3.0))
            except HTTPError:
                continue
            if not isinstance(item, dict) or item.get("type") != "series" or not item.get("episodes"):
                continue
            names = (item.get("name"), item.get("originalName"))
            if exact not in {" ".join(str(name or "").split()).casefold() for name in names}:
                continue
            if result := self._series_result(item):
                if result.tmdb_id == tmdb_id:
                    results.append(result)
        return results

    def list_series(self, page: int = 1) -> List[FilmpalastSeriesResult]:
        if page != 1:
            return []
        data = self._catalog("series", "")
        return [
            result
            for item in data.get("items", [])
            if isinstance(item, dict) and item.get("type") == "series"
            for result in [self._series_result(item)]
            if result is not None
        ]

    def _series_item(self, tmdb_id: str, *, timeout: float = 25):
        return self._post("item", {
            "type": "series",
            "ids": {"tmdb_id": tmdb_id},
            "name": "",
        }, timeout=timeout)

    def get_series(self, url_or_slug: str) -> Optional[FilmpalastSeries]:
        tmdb_id = self._tmdb_id(url_or_slug)
        if not tmdb_id:
            return None
        data = self._series_item(tmdb_id)
        if not isinstance(data, dict) or data.get("type") != "series":
            return None
        name = str(data.get("name") or data.get("originalName") or tmdb_id).strip()
        slug = self._slugify(name)
        seasons: Dict[int, List[SeriesEpisode]] = {}
        seen: set[tuple[int, int]] = set()
        for item in data.get("episodes") or []:
            if not isinstance(item, dict):
                continue
            try:
                season = int(item.get("season"))
                episode = int(item.get("episode"))
            except (TypeError, ValueError):
                continue
            if season < 0 or episode < 1 or (season, episode) in seen:
                continue
            seen.add((season, episode))
            episode_slug = (
                f"{SOURCE_PREFIX}{tmdb_id}:{slug}-s{season:02d}e{episode:02d}"
            )
            seasons.setdefault(season, []).append(SeriesEpisode(
                season=season,
                episode=episode,
                slug=episode_slug,
                url=f"{BASE_URL}/item?type=series&id={tmdb_id}",
                release_name=str(item.get("name") or ""),
            ))
        for episodes in seasons.values():
            episodes.sort(key=lambda item: item.episode)
        if not seasons:
            return None
        images = data.get("images") if isinstance(data.get("images"), dict) else {}
        return FilmpalastSeries(
            title=name,
            base_slug=f"{SOURCE_PREFIX}{tmdb_id}:{slug}",
            url=f"{BASE_URL}/item?type=series&id={tmdb_id}",
            cover_url=str(images.get("poster") or ""),
            description=str(data.get("description") or ""),
            year=str(data.get("releaseDate") or "")[:4],
            genres=[str(value) for value in data.get("genres") or [] if value],
            seasons=seasons,
        )

    def get_movie(self, url_or_slug: str) -> Optional[FilmpalastMovie]:
        if str(url_or_slug or "").startswith(MOVIE_SOURCE_PREFIX):
            return self._get_feature_movie(url_or_slug)
        parsed = parse_episode_slug(url_or_slug)
        if not parsed:
            return None
        base_slug, season, episode = parsed
        tmdb_id = self._tmdb_id(base_slug)
        if not tmdb_id:
            return None
        if huhu_audio_rejected((int(tmdb_id), season, episode)):
            return None
        title = self._title_from_slug(base_slug)
        sources = self._post("source", {
            "type": "series",
            "ids": {"tmdb_id": tmdb_id},
            "name": title,
            "episode": {
                "ids": {},
                "season": season,
                "episode": episode,
            },
        })
        hosters = self._source_hosters(sources)
        if not hosters:
            return None
        display_title = title.replace("-", " ").strip().title() or "Serie"
        return FilmpalastMovie(
            title=f"{display_title} S{season:02d}E{episode:02d}",
            url=f"{BASE_URL}/item?type=series&id={tmdb_id}&season={season}&episode={episode}",
            hosters=hosters,
        )

    def get_episode_languages(self, url_or_slug: str) -> tuple[str, ...]:
        """Liest die explizit von HUHU gemeldeten Sprachen einer Episode.

        Die Information dient nur der Darstellung. Ein Download wird weiterhin
        ausschliesslich über die in ``_source_hosters`` erlaubten DE-Quellen
        vorbereitet.
        """
        parsed = parse_episode_slug(url_or_slug)
        if not parsed:
            return ()
        base_slug, season, episode = parsed
        tmdb_id = self._tmdb_id(base_slug)
        if not tmdb_id:
            return ()
        if huhu_audio_rejected((int(tmdb_id), season, episode)):
            return ()
        sources = self._post("source", {
            "type": "series",
            "ids": {"tmdb_id": tmdb_id},
            "name": self._title_from_slug(base_slug),
            "episode": {
                "ids": {},
                "season": season,
                "episode": episode,
            },
        })
        return self._source_stream_languages(sources)

    def _get_feature_movie(self, url_or_slug: str) -> Optional[FilmpalastMovie]:
        tmdb_id = self._tmdb_id(url_or_slug)
        if not tmdb_id:
            return None
        title = self._title_from_slug(url_or_slug)
        sources = self._post("source", {
            "type": "movie",
            "ids": {"tmdb_id": tmdb_id},
            "name": title,
        })
        hosters = self._source_hosters(sources)
        if not hosters:
            return None
        display_title = title.replace("-", " ").strip().title() or "Film"
        return FilmpalastMovie(
            title=display_title,
            url=f"{BASE_URL}/item?type=movie&id={tmdb_id}",
            hosters=hosters,
        )

    def _catalog(self, media_type: str, search: str) -> dict:
        return self._post("catalog", {
            "catalogId": f"tmdb.{media_type}",
            "id": "",
            "adult": False,
            "search": search,
            "sort": "popularity",
            "filter": {},
            "cursor": None,
        })

    def _source_hosters(self, sources) -> List[HosterInfo]:
        if not isinstance(sources, list):
            return []
        hosters: List[HosterInfo] = []
        seen_urls: set[str] = set()
        for source in sources:
            if not isinstance(source, dict) or source.get("type") != "url":
                continue
            url = str(source.get("url") or "").strip()
            if not url.startswith(("http://", "https://")) or url in seen_urls:
                continue
            # Huhu liefert teils BS.to-Episodenseiten statt eines Hosters.
            # Diese benoetigen erneut den dortigen CAPTCHA-geschuetzten Klick
            # und sind daher keine zulaessige direkte Downloadquelle.
            host = (urlparse(url).hostname or "").casefold()
            if host == "bs.to" or host.endswith(".bs.to"):
                continue
            raw_languages = source.get("languages")
            if not isinstance(raw_languages, (list, tuple)):
                raw_languages = [raw_languages] if raw_languages else []
            languages = {
                normalize_content_language(value)
                for value in raw_languages
                if normalize_content_language(value)
            }
            # The API's locale is not proof of the actual stream language.
            # Sources without an explicit German language must fail closed.
            if "de" not in languages:
                continue
            seen_urls.add(url)
            hosters.append(HosterInfo(
                name=self._hoster_name(url, str(source.get("name") or "Huhu")),
                url=url,
                language="de",
                quality=str(source.get("tag") or ""),
            ))
        return hosters

    @staticmethod
    def _source_stream_languages(sources) -> tuple[str, ...]:
        """Gibt nur Sprachen realer, direkter HUHU-Streamquellen zurück."""
        if not isinstance(sources, list):
            return ()
        languages: set[str] = set()
        for source in sources:
            if not isinstance(source, dict) or source.get("type") != "url":
                continue
            url = str(source.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                continue
            host = (urlparse(url).hostname or "").casefold()
            if host == "bs.to" or host.endswith(".bs.to"):
                continue
            raw_languages = source.get("languages")
            if not isinstance(raw_languages, (list, tuple)):
                raw_languages = [raw_languages] if raw_languages else []
            languages.update(
                normalized
                for value in raw_languages
                if (normalized := normalize_content_language(value))
            )
        return tuple(sorted(languages))

    def _post(self, endpoint: str, payload: dict, *, timeout: float = 25):
        response = self.session.post(
            f"{BASE_URL}/mediaurl-{endpoint}.json",
            json={"language": "de", "region": "DE", **payload},
            timeout=timeout,
            headers={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json; charset=utf-8",
                "Origin": BASE_URL,
                "Referer": f"{BASE_URL}/",
            },
        )
        text = str(getattr(response, "text", "") or "")
        status = int(getattr(response, "status_code", 0) or 0)
        low = text[:20_000].casefold()
        looks_like_html = text.lstrip().startswith(("<", "<!"))
        if status in {403, 429, 503} or (
            looks_like_html and any(marker in low for marker in _BLOCK_MARKERS)
        ):
            reason = "rate_limit" if status == 429 or "too many requests" in low else "cloudflare_gate"
            raise ProviderBlockedError(reason, status)
        response.raise_for_status()
        try:
            data = response.json()
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"Huhu lieferte keine gueltige JSON-Antwort ({endpoint})") from exc
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(f"Huhu API-Fehler: {data['error']}")
        return data

    def _series_result(self, item: dict) -> Optional[FilmpalastSeriesResult]:
        ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
        tmdb_id = str(ids.get("tmdb_id") or "").strip()
        name = str(item.get("name") or item.get("originalName") or "").strip()
        if not tmdb_id.isdigit() or not name:
            return None
        slug = self._slugify(name)
        images = item.get("images") if isinstance(item.get("images"), dict) else {}
        year_match = re.search(r"\b(19|20)\d{2}\b", str(item.get("releaseDate") or ""))
        base_slug = f"{SOURCE_PREFIX}{tmdb_id}:{slug}"
        return FilmpalastSeriesResult(
            title=f"{name}  [Huhu]",
            base_slug=base_slug,
            sample_slug=base_slug,
            sample_url=f"{BASE_URL}/item?type=series&id={tmdb_id}",
            year=year_match.group(0) if year_match else "",
            cover_url=str(images.get("poster") or ""),
            tmdb_id=tmdb_id,
        )

    def _movie_result(self, item: dict) -> Optional[FilmpalastSearchResult]:
        ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
        tmdb_id = str(ids.get("tmdb_id") or "").strip()
        name = str(item.get("name") or item.get("originalName") or "").strip()
        if not tmdb_id.isdigit() or not name:
            return None
        slug = self._slugify(name)
        images = item.get("images") if isinstance(item.get("images"), dict) else {}
        year_match = re.search(r"\b(19|20)\d{2}\b", str(item.get("releaseDate") or ""))
        return FilmpalastSearchResult(
            title=f"{name}  [Huhu]",
            slug=f"{MOVIE_SOURCE_PREFIX}{tmdb_id}:{slug}",
            url=f"{BASE_URL}/item?type=movie&id={tmdb_id}",
            year=year_match.group(0) if year_match else "",
            is_movie=True,
            cover_url=str(images.get("poster") or ""),
        )

    @staticmethod
    def _tmdb_id(value: str) -> str:
        raw = str(value or "").strip()
        if raw.startswith(("https://", "http://")):
            parsed = urlparse(raw)
            if parsed.hostname not in {"huhu.to", "www.huhu.to"}:
                return ""
            route = re.fullmatch(r"/item/tmdb/(?:series|movie)/([1-9][0-9]*)/?", parsed.fragment)
            if route:
                return route.group(1)
        for prefix in (SOURCE_PREFIX, MOVIE_SOURCE_PREFIX):
            if raw.startswith(prefix):
                raw = raw[len(prefix):]
                break
        match = re.match(r"(\d+)(?::|$)", raw)
        if not match:
            match = re.search(r"[?&]id=(\d+)", raw)
        return match.group(1) if match else ""

    @staticmethod
    def _title_from_slug(value: str) -> str:
        raw = str(value or "")
        for prefix in (SOURCE_PREFIX, MOVIE_SOURCE_PREFIX):
            if raw.startswith(prefix):
                raw = raw[len(prefix):]
                break
        return raw.split(":", 1)[1] if ":" in raw else ""

    @staticmethod
    def _slugify(value: str) -> str:
        value = str(value or "").casefold().replace("&", " und ")
        for source, target in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
            value = value.replace(source, target)
        value = re.sub(r"[^a-z0-9]+", "-", value)
        return value.strip("-") or "serie"

    @staticmethod
    def _hoster_name(url: str, fallback: str) -> str:
        host = (urlparse(url).hostname or "").casefold()
        labels = {
            "voe": "VOE",
            "dood": "Doodstream",
            "filemoon": "Filemoon",
            "supervideo": "Supervideo",
            "vidoza": "Vidoza",
            "veev": "Veev",
        }
        for marker, label in labels.items():
            if marker in host:
                return label
        return fallback or host or "Huhu"
