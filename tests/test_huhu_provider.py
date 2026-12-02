from types import SimpleNamespace
import asyncio

import pytest
from curl_cffi.requests.exceptions import HTTPError

import core.config as config
import server
from providers.huhu import HuhuScraper
from providers.models import FilmpalastMovie, HosterInfo
from media.session_manager import ProviderBlockedError


class Response:
    def __init__(self, data, status=200, text=""):
        self._data = data
        self.status_code = status
        self.text = text

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def scraper_with(*responses):
    scraper = HuhuScraper()
    pending = iter(responses)
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return next(pending)

    scraper.session = SimpleNamespace(post=post)
    return scraper, calls


def test_huhu_search_and_series_use_tmdb_id_and_exact_episode_numbers():
    catalog = Response({"items": [{
        "type": "series",
        "ids": {"tmdb_id": "123"},
        "name": "Exact Show",
        "releaseDate": "2024-01-02",
        "images": {"poster": "https://image.invalid/poster.jpg"},
    }]})
    item = Response({
        "type": "series",
        "ids": {"tmdb_id": "123"},
        "name": "Exact Show",
        "episodes": [
            {"season": 2, "episode": 5, "name": "Five"},
            {"season": 2, "episode": 4, "name": "Four"},
            {"season": 3, "episode": 1, "name": "Next"},
        ],
        "images": {},
    })
    scraper, calls = scraper_with(catalog, item)

    results = scraper.search_series("Exact Show")
    series = scraper.get_series(results[0].sample_slug)

    assert results[0].title == "Exact Show  [Huhu]"
    assert results[0].base_slug == "huhu:123:exact-show"
    assert [(ep.season, ep.episode) for ep in series.seasons[2]] == [(2, 4), (2, 5)]
    assert series.seasons[2][0].slug == "huhu:123:exact-show-s02e04"
    assert calls[0][1]["json"]["catalogId"] == "tmdb.series"
    assert calls[1][1]["json"]["ids"] == {"tmdb_id": "123"}


def test_huhu_series_detail_url_uses_id_without_catalog_search():
    scraper, calls = scraper_with(Response({
        "type": "series",
        "name": "Trinity",
        "episodes": [{"season": 1, "episode": 1}],
    }))
    series = scraper.get_series("https://huhu.to/#/item/tmdb/series/294607")
    assert series.base_slug == "huhu:294607:trinity"
    assert series.all_episodes[0].slug == "huhu:294607:trinity-s01e01"
    assert len(calls) == 1
    assert calls[0][0].endswith("/mediaurl-item.json")
    assert calls[0][1]["json"]["ids"] == {"tmdb_id": "294607"}
    assert scraper.get_series("https://example.invalid/#/item/tmdb/series/294607") is None


def test_huhu_catalog_error_recovers_exact_series_via_public_tmdb():
    class CatalogError(Response):
        def raise_for_status(self):
            raise HTTPError("HTTP 500", 0, self)

    scraper, calls = scraper_with(
        CatalogError({}, status=500),
        Response({"type": "series", "name": "Trinity", "releaseDate": "2026-12-01",
                  "images": {"poster": "https://image.invalid/trinity.jpg"},
                  "ids": {"tmdb_id": 294607}, "episodes": [{"season": 1, "episode": 1}]}),
        Response({"type": "series", "name": "Other title", "ids": {"tmdb_id": 26533},
                  "episodes": [{"season": 1, "episode": 1}]}),
    )
    scraper.session.get = lambda *_args, **_kwargs: Response({}, text="""
        <a href="/tv/294607-trinity"></a><a href="/tv/294607-trinity">Trinity</a>
        <a href="/tv/26533-trinity">Trinity</a><a href="/tv/12-trinity-blood">Trinity Blood</a>
    """)
    results = scraper.search_series("trinity")
    assert [(r.title, r.tmdb_id, r.year, r.cover_url) for r in results] == [
        ("Trinity  [Huhu]", "294607", "2026", "https://image.invalid/trinity.jpg"),
    ]
    assert [call[1]["json"]["ids"]["tmdb_id"] for call in calls[1:]] == ["294607", "26533"]


def test_huhu_movie_search_and_source_use_exact_tmdb_id():
    catalog = Response({"items": [{
        "type": "movie",
        "ids": {"tmdb_id": "550"},
        "name": "Fight Club",
        "releaseDate": "1999-10-15",
        "images": {"poster": "https://image.invalid/fight-club.jpg"},
    }]})
    sources = Response([
        {"type": "url", "url": "https://voe.sx/e/one", "languages": ["de"]},
        {"type": "url", "url": "https://dood.to/d/two", "languages": ["en"]},
    ])
    scraper, calls = scraper_with(catalog, sources)

    results = scraper.search("Fight Club")
    movie = scraper.get_movie(results[0].slug)

    assert results[0].title == "Fight Club  [Huhu]"
    assert results[0].slug == "huhu-movie:550:fight-club"
    assert results[0].year == "1999"
    assert movie.title == "Fight Club"
    assert [hoster.name for hoster in movie.hosters] == ["VOE"]
    assert calls[0][1]["json"]["catalogId"] == "tmdb.movie"
    assert calls[1][1]["json"] == {
        "language": "de",
        "region": "DE",
        "type": "movie",
        "ids": {"tmdb_id": "550"},
        "name": "fight-club",
    }


def test_huhu_episode_sources_keep_only_german_direct_hoster_urls():
    sources = Response([
        {"type": "url", "url": "https://voe.sx/e/one", "languages": ["de"], "tag": "1080p"},
        {"type": "url", "url": "https://dood.to/d/two", "languages": ["de"]},
        {"type": "url", "url": "https://filemoon.to/e/three", "languages": ["en"]},
        {"type": "url", "url": "https://voe.sx/e/unknown"},
        {"type": "url", "url": "https://bs.to/serie/x/1/1", "languages": ["de"]},
        {"type": "url", "url": "https://voe.sx/e/one", "languages": ["de"]},
    ])
    scraper, calls = scraper_with(sources)

    movie = scraper.get_movie("huhu:123:exact-show-s02e04")

    assert [hoster.name for hoster in movie.hosters] == ["VOE", "Doodstream"]
    assert [hoster.language for hoster in movie.hosters] == ["de", "de"]
    payload = calls[0][1]["json"]
    assert payload["ids"] == {"tmdb_id": "123"}
    assert payload["episode"] == {"ids": {}, "season": 2, "episode": 4}


def test_huhu_english_only_source_is_not_a_german_episode():
    scraper, _calls = scraper_with(Response([
        {"type": "url", "url": "https://voe.sx/e/english", "languages": ["en"]},
        {"type": "url", "url": "https://voe.sx/e/unknown"},
    ]))

    assert scraper.get_movie("huhu:123:exact-show-s09e17") is None


def test_huhu_episode_languages_expose_english_only_direct_sources():
    scraper, _calls = scraper_with(Response([
        {"type": "url", "url": "https://voe.sx/e/english", "languages": ["en"]},
        {"type": "url", "url": "https://bs.to/serie/x/9/17", "languages": ["de"]},
    ]))

    assert scraper.get_episode_languages("huhu:123:exact-show-s09e17") == ("en",)


@pytest.mark.parametrize("status, text, reason", [
    (429, "too many requests", "rate_limit"),
    (403, "cloudflare turnstile", "cloudflare_gate"),
])
def test_huhu_protection_responses_are_respected(status, text, reason):
    scraper, _calls = scraper_with(Response({}, status=status, text=text))
    with pytest.raises(ProviderBlockedError) as error:
        scraper.search_series("Exact Show")
    assert error.value.reason == reason


def test_catalog_migration_enables_huhu_for_series_once(monkeypatch):
    writes = []
    monkeypatch.setattr(config, "_update_all", lambda values: writes.append(values) or True)
    old = {
        "provider_catalog_revision": "9",
        "series_provider_priority": "serienstream,moflix",
        "series_provider_enabled": "serienstream",
        "movie_provider_enabled": "huhu,filmpalast",
    }

    migrated = config._migrate_provider_catalog(old)

    assert "huhu" in migrated["series_provider_priority"].split(",")
    assert set(migrated["series_provider_enabled"].split(",")) == {"huhu", "serienstream"}
    assert migrated["movie_provider_enabled"] == old["movie_provider_enabled"]
    migrated["series_provider_enabled"] = "serienstream"
    assert config._migrate_provider_catalog(migrated)["series_provider_enabled"] == "serienstream"
    assert len(writes) == 1


def test_huhu_episode_audio_rejection_persists_across_urls(monkeypatch, tmp_path):
    from media import rejected_episode_audio as rejected

    monkeypatch.setattr(rejected, "_path", lambda: tmp_path / "rejected.sqlite3")
    episode_url = "https://huhu.to/item?id=42&type=series&season=1&episode=3"
    episode = rejected.huhu_episode_identity(episode_url)
    assert episode == (42, 1, 3)
    assert not rejected.huhu_audio_rejected(episode)
    assert rejected.reject_huhu_audio(episode)
    assert rejected.huhu_audio_rejected(rejected.huhu_episode_identity(episode_url + "&token=changed"))
    assert not rejected.huhu_audio_rejected((42, 1, 4))
    scraper, calls = scraper_with(Response([]))
    assert scraper.get_movie("huhu:42:exact-show-s01e03") is None
    assert scraper.get_episode_languages("huhu:42:exact-show-s01e03") == ()
    assert not calls
    assert rejected.huhu_episode_identity("https://huhu.to/item?id=42&type=movie") is None


def test_movie_provider_migration_puts_filmpalast_then_huhu_and_filmfrei_last(
    monkeypatch,
):
    writes = []
    monkeypatch.setattr(config, "_update_all", lambda values: writes.append(values) or True)
    old = {
        "provider_catalog_revision": "2",
        "movie_provider_priority": (
            "huhu,filmpalast,megakino,moflix,einschalten,kinox,"
            "kinoger,xcine,sflix,ridomovies"
        ),
        "movie_provider_enabled": (
            "filmfrei24,filmpalast,megakino,moflix,einschalten,kinox,"
            "kinoger,xcine,sflix,ridomovies"
        ),
    }

    migrated = config._migrate_provider_catalog(old)
    order = migrated["movie_provider_priority"].split(",")

    assert order[:2] == ["filmpalast", "huhu"]
    assert order[2] == "filmo"
    assert order[-1] == "filmfrei24"
    assert "huhu" in migrated["movie_provider_enabled"].split(",")
    assert "filmo" in migrated["movie_provider_enabled"].split(",")
    assert writes == [{
        "provider_catalog_revision": str(config.PROVIDER_CATALOG_REVISION),
        "movie_provider_priority": migrated["movie_provider_priority"],
        "movie_provider_enabled": migrated["movie_provider_enabled"],
    }]


def test_filmo_migration_preserves_revision_three_user_choices(monkeypatch):
    writes = []
    monkeypatch.setattr(config, "_update_all", lambda values: writes.append(values) or True)
    old = {
        "provider_catalog_revision": "3",
        "movie_provider_priority": "megakino,filmpalast,filmfrei24",
        "movie_provider_enabled": "megakino,filmpalast",
    }

    migrated = config._migrate_provider_catalog(old)

    assert migrated["movie_provider_priority"].split(",")[:2] == ["megakino", "filmpalast"]
    assert "filmo" in migrated["movie_provider_priority"].split(",")
    assert "filmo" in migrated["movie_provider_enabled"].split(",")
    assert "huhu" not in migrated["movie_provider_enabled"].split(",")
    assert writes[0]["provider_catalog_revision"] == str(config.PROVIDER_CATALOG_REVISION)


def test_english_provider_migration_enables_both_media_once(monkeypatch):
    writes = []
    monkeypatch.setattr(config, "_update_all", lambda values: writes.append(values) or True)
    old = {
        "provider_catalog_revision": "7",
        "movie_provider_priority": "filmpalast",
        "movie_provider_enabled": "filmpalast",
        "series_provider_priority": "serienstream",
        "series_provider_enabled": "serienstream",
    }
    migrated = config._migrate_provider_catalog(old)
    additions = {"vidsrc", "vixsrc", "vidrift", "vidlink", "vidrock", "moviebox"}
    for media in ("movie", "series"):
        for setting in ("priority", "enabled"):
            providers = migrated[f"{media}_provider_{setting}"].split(",")
            assert all(providers.count(provider) == 1 for provider in additions)
    assert len(writes) == 1
    assert migrated["provider_catalog_revision"] == str(config.PROVIDER_CATALOG_REVISION)

    migrated["series_provider_enabled"] = "serienstream"
    assert config._migrate_provider_catalog(migrated)["series_provider_enabled"] == "serienstream"
    assert len(writes) == 1


def test_new_install_movie_defaults_start_with_filmpalast_then_huhu():
    assert config.MOVIE_PROVIDER_DEFAULTS[:2] == ("filmpalast", "huhu")
    assert config.MOVIE_PROVIDER_DEFAULTS[2] == "filmo"
    assert config.MOVIE_PROVIDER_DEFAULTS[-1] == "filmfrei24"


def test_server_routes_huhu_movie_slug_to_huhu_adapter(monkeypatch):
    movie = FilmpalastMovie(
        title="Fight Club",
        url="https://huhu.to/item?type=movie&id=550",
        hosters=[HosterInfo("VOE", "https://voe.sx/e/one")],
    )
    calls = []
    scraper = SimpleNamespace(
        get_movie=lambda slug: calls.append(slug) or movie,
    )
    monkeypatch.setattr(server, "get_huhu_scraper", lambda: scraper)

    loaded = server.load_movie_for_slug("huhu-movie:550:fight-club")

    assert calls == ["huhu-movie:550:fight-club"]
    assert loaded.provider == "huhu"
    assert loaded.content_language == "de"


def test_shared_episode_language_endpoint_rejects_serienstream_english_only_for_de(monkeypatch):
    import api.api_discovery_router as discovery

    de_slug = "serienstream:ahs-s13e02"
    en_slug = "serienstream:ahs-s13e03"

    def movie_for(slug):
        language = "Deutsch" if slug == de_slug else "Englisch"
        return FilmpalastMovie(
            title="American Horror Story",
            url=f"https://serienstream.to/{slug}",
            provider="serienstream",
            hosters=[HosterInfo("VOE", f"https://voe.example/{slug}", language)],
        )

    monkeypatch.setattr(discovery, "provider_priority", lambda _kind: ["serienstream"])
    monkeypatch.setattr(discovery, "provider_for_value", lambda _slug: "serienstream")
    monkeypatch.setattr(discovery, "state", SimpleNamespace(
        content_languages={"de"},
    ))
    monkeypatch.setattr(discovery, "load_movie_for_slug", movie_for)

    body = discovery.SeriesEpisodeLanguagesBody(
        provider="serienstream", slugs=[de_slug, en_slug],
    )
    result = asyncio.run(discovery.api_series_episode_languages(body))

    assert result["available"] == {de_slug: True, en_slug: False}
    assert result["languages"] == {de_slug: ["de"], en_slug: ["en"]}


def test_shared_episode_language_endpoint_uses_concrete_multilingual_provider_tracks(monkeypatch):
    import api.api_discovery_router as discovery

    slug = "moviebox:123-s01e03"
    movie = FilmpalastMovie(
        title="Fixture S01E03",
        url=slug,
        provider="moviebox",
        content_language="en",
        hosters=[
            HosterInfo("MovieBox HLS", "https://example.test/en.m3u8", "en"),
            HosterInfo("MovieBox HLS", "https://example.test/de.m3u8", "de"),
        ],
    )

    monkeypatch.setattr(discovery, "provider_priority", lambda _kind: ["moviebox"])
    monkeypatch.setattr(discovery, "provider_for_value", lambda _slug: "moviebox")
    monkeypatch.setattr(discovery, "state", SimpleNamespace(content_languages={"de"}))
    monkeypatch.setattr(discovery, "load_movie_for_slug", lambda _slug: movie)

    body = discovery.SeriesEpisodeLanguagesBody(provider="moviebox", slugs=[slug])
    result = asyncio.run(discovery.api_series_episode_languages(body))

    assert result["available"] == {slug: True}
    assert result["languages"] == {slug: ["de", "en"]}


def test_shared_episode_language_endpoint_fails_closed_when_track_language_unknown(monkeypatch):
    import api.api_discovery_router as discovery

    slug = "moviebox:123-s01e04"
    movie = FilmpalastMovie(
        title="Fixture S01E04",
        url=slug,
        provider="moviebox",
        hosters=[HosterInfo("MovieBox MP4", "https://example.test/file.mp4", "")],
    )

    monkeypatch.setattr(discovery, "provider_priority", lambda _kind: ["moviebox"])
    monkeypatch.setattr(discovery, "provider_for_value", lambda _slug: "moviebox")
    monkeypatch.setattr(discovery, "state", SimpleNamespace(content_languages={"de"}))
    monkeypatch.setattr(discovery, "load_movie_for_slug", lambda _slug: movie)

    body = discovery.SeriesEpisodeLanguagesBody(provider="moviebox", slugs=[slug])
    result = asyncio.run(discovery.api_series_episode_languages(body))

    assert result["available"] == {slug: False}
    assert result["languages"] == {slug: []}

def test_shared_language_probe_missing_episode_is_retryable_and_preserves_other_results(monkeypatch):
    import api.api_discovery_router as discovery
    import api.api_library_router as library

    missing = "serienstream:fixture-s01e01"
    german = "serienstream:fixture-s01e02"
    english = "serienstream:fixture-s01e03"
    recovered = [False]
    def movie_for(slug):
        if slug == missing and not recovered[0]:
            return None
        return FilmpalastMovie("Fixture", slug, hosters=[HosterInfo(
            "VOE", "https://example.test/video", "Englisch" if slug == english else "Deutsch")])
    monkeypatch.setattr(discovery, "provider_priority", lambda _kind: ["serienstream"])
    monkeypatch.setattr(discovery, "provider_for_value", lambda _slug: "serienstream")
    monkeypatch.setattr(discovery, "state", SimpleNamespace(content_languages={"de"}))
    monkeypatch.setattr(discovery, "load_movie_for_slug", movie_for)
    recorded = []
    monkeypatch.setattr(library, "record_watchlist_episode_languages", lambda languages: recorded.append(languages))
    body = discovery.SeriesEpisodeLanguagesBody(provider="serienstream", slugs=[missing, german, english])
    result = asyncio.run(discovery.api_series_episode_languages(body))
    assert result["pending"] == [missing]
    assert result["available"] == {german: True, english: False}
    assert result["languages"] == {german: ["de"], english: ["en"]}
    assert missing not in recorded[0]
    recovered[0] = True
    result = asyncio.run(discovery.api_series_episode_languages(body))
    assert "pending" not in result
    assert result["available"][missing] is True
    assert result["languages"][missing] == ["de"]
