from pathlib import Path
import time
import pytest
import asyncio
import threading
from types import SimpleNamespace

from bs4 import BeautifulSoup
from fastapi import HTTPException

import core.config as config
from providers.aniworld import (
    AniWorldAnime,
    AniWorldEpisode,
    AniWorldScraper,
    aniworld_episode_page,
)
from providers.catalog import provider_for_source, provider_keys


class _Response:
    def __init__(self, body=b"", status_code=200, headers=None, json_body=None):
        self.content = body
        self.status_code = status_code
        self.headers = headers or {}
        self._json_body = json_body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self):
        return self._json_body


class _Session:
    def __init__(self, pages):
        self.pages = pages
        self.headers = {}

    def get(self, url, **_kwargs):
        return self.pages[url]

    def post(self, _url, **_kwargs):
        return _Response(json_body=[])


def test_search_recovers_from_ajax_outage_using_catalog_and_aliases(monkeypatch):
    scraper = AniWorldScraper(session=_Session({}))
    def unavailable(*_args, **_kwargs):
        raise RuntimeError("Cloudflare 520")
    monkeypatch.setattr(scraper.session, "post", unavailable)
    monkeypatch.setattr(scraper, "_soup", lambda _url: BeautifulSoup('''
        <div id="seriesContainer"><div class="genre">
        <a href="/anime/stream/demon-slayer" data-alternative-title="Kimetsu no Yaiba">Demon Slayer</a>
        </div></div>''', "html.parser"))
    result = scraper.browse(mode="search", query="kimetsu yaiba")
    assert [entry["id"] for entry in result["results"]] == ["demon-slayer"]
    assert result["results"][0]["provider"] == "aniworld"


def test_cached_search_paginates_without_ajax_requests(monkeypatch):
    scraper = AniWorldScraper(session=_Session({}))
    scraper._catalog_cache = (time.time(), [AniWorldAnime(id=f"test-{i}", title=f"Test {i}") for i in range(30)])
    monkeypatch.setattr(scraper.session, "post", lambda *_args, **_kwargs: pytest.fail("cached search must not use AJAX"))
    result = scraper.browse(mode="search", query="test", page=2, limit=22)
    assert result["total"] == 30
    assert result["page"] == 2
    assert len(result["results"]) == 8


def test_search_recovers_from_invalid_ajax_payload(monkeypatch):
    scraper = AniWorldScraper(session=_Session({}))
    monkeypatch.setattr(scraper.session, "post", lambda *_args, **_kwargs: _Response(json_body={"error": "upstream unavailable"}))
    monkeypatch.setattr(scraper, "_catalog", lambda **_kwargs: [AniWorldAnime(id="bleach", title="Bleach")])
    assert scraper.browse(mode="search", query="bleach")["results"][0]["id"] == "bleach"


def test_cold_search_finds_catalog_alias_when_ajax_returns_no_match(monkeypatch):
    scraper = AniWorldScraper(session=_Session({}))
    monkeypatch.setattr(scraper, "_catalog", lambda: [AniWorldAnime(
        id="demon-slayer", title="Demon Slayer", alternative_titles=["Kimetsu no Yaiba"],
    )])
    assert scraper.browse(mode="search", query="kimetsu yaiba")["results"][0]["id"] == "demon-slayer"


@pytest.mark.parametrize("invalid_html", [False, True])
def test_search_retains_stale_catalog_during_outage(monkeypatch, invalid_html):
    scraper = AniWorldScraper(session=_Session({}))
    scraper._catalog_cache = (time.time() - 1800, [AniWorldAnime(id="bleach", title="Bleach")])
    def unavailable(_url):
        if invalid_html:
            return BeautifulSoup("<html>Cloudflare error</html>", "html.parser")
        raise RuntimeError("Cloudflare 520")
    monkeypatch.setattr(scraper, "_soup", unavailable)
    result = scraper.browse(mode="search", query="bleach")
    assert result["results"][0]["id"] == "bleach"
    assert "gespeicherten" in result["notice"]
    assert scraper.has_cached_catalog()


def test_search_outage_without_any_catalog_is_not_reported_as_no_results(monkeypatch):
    scraper = AniWorldScraper(session=_Session({}))
    def unavailable(*_args, **_kwargs):
        raise RuntimeError("Cloudflare 520")
    monkeypatch.setattr(scraper.session, "post", unavailable)
    monkeypatch.setattr(scraper, "_soup", unavailable)
    with pytest.raises(RuntimeError):
        scraper.browse(mode="search", query="bleach")


def test_cached_search_remains_available_during_provider_cooldown(monkeypatch):
    import server  # noqa: F401 - register the application service backend
    import api.api_discovery_router as discovery
    scraper = AniWorldScraper(session=_Session({}))
    scraper._catalog_cache = (time.time(), [AniWorldAnime(id="bleach", title="Bleach")])
    monkeypatch.setattr(discovery, "state", SimpleNamespace(
        provider_enabled={"anime": ["aniworld"]}, content_languages={"de"}, aniworld_lock=threading.RLock(),
        provider_health=SimpleNamespace(routing_allowed=lambda _provider: False, status=lambda _provider: {"state": "degraded"}),
    ))
    monkeypatch.setattr(discovery, "get_aniworld_scraper", lambda: scraper)
    monkeypatch.setattr(scraper, "browse", lambda **_kwargs: pytest.fail("cached search must not probe the offline provider"))
    result = asyncio.run(discovery.api_aniworld(mode="search", query="bleach"))
    assert result["results"][0]["id"] == "bleach"
    assert "gespeicherten" in result["notice"]
    discovery.state.provider_enabled["anime"] = []
    assert asyncio.run(discovery.api_aniworld(mode="search", query="bleach"))["disabled"] is True


def _detail_html():
    return b"""
    <h1 itemprop="name"><span>Test Anime</span></h1>
    <span itemprop="startDate">2024</span>
    <div itemprop="description">Eine ausreichend lange Testbeschreibung.</div>
    <div class="seriesCoverBox"><img data-src="/cover.jpg"></div>
    <a href="/anime/stream/test-anime/staffel-1">1</a>
    <table class="seasonEpisodesList"><tbody><tr>
      <td><a href="/anime/stream/test-anime/staffel-1/episode-2">Folge 2</a></td>
      <td class="seasonEpisodeTitle">Der Anfang</td>
      <td class="editFunctions">
        <img class="flag" src="/public/img/german.svg">
        <img class="flag" src="/public/img/japanese-german.svg">
      </td>
    </tr></tbody></table>
    """


def test_aniworld_is_registered_as_german_anime_provider():
    assert "aniworld" in provider_keys("anime")
    assert provider_for_source("aniworld:test-anime|dub-s01e002") == "aniworld"
    assert (
        provider_for_source("https://aniworld.to/anime/test-anime") == "aniworld"
    )


def test_existing_installation_enables_aniworld_once(monkeypatch):
    writes = []
    monkeypatch.setattr(
        config, "_update_all", lambda values: writes.append(values) or True
    )
    old = {
        "provider_catalog_revision": "4",
        "anime_provider_priority": "mkissa",
        "anime_provider_enabled": "mkissa",
        "content_languages": "de",
    }

    migrated = config._migrate_provider_catalog(old)

    assert migrated["anime_provider_priority"] == "aniworld,mkissa"
    assert migrated["anime_provider_enabled"] == "mkissa,aniworld"
    assert writes == [
        {
            "provider_catalog_revision": str(config.PROVIDER_CATALOG_REVISION),
            "anime_provider_priority": "aniworld,mkissa",
            "anime_provider_enabled": "mkissa,aniworld",
        }
    ]

    migrated["anime_provider_enabled"] = "mkissa"
    assert (
        config._migrate_provider_catalog(migrated)["anime_provider_enabled"] == "mkissa"
    )
    assert len(writes) == 1


def test_german_aniworld_settings_remain_visible_without_english():
    core = (Path(__file__).parents[1] / "web" / "js/shell/actions.js").read_text(encoding="utf-8")

    assert 'querySelectorAll(".anime-tab-button")' in core
    assert 'querySelectorAll(".provider-source-lane.is-anime")' in core
    assert 'getProviders().matchesLanguages(provider)' in core


def test_detail_and_episode_hosters_preserve_track_and_season():
    base = "https://aniworld.to/anime/test-anime"
    episode_url = f"{base}/staffel-1/episode-2"
    episode_html = b"""
    <li data-lang-key="1" data-link-target="/redirect/123"><h4>VOE</h4></li>
    <li data-lang-key="3" data-link-target="/redirect/456"><h4>Filemoon</h4></li>
    """
    scraper = AniWorldScraper(
        session=_Session(
            {
                base: _Response(_detail_html()),
                episode_url: _Response(episode_html),
            }
        )
    )
    anime = scraper.get_anime("test-anime")
    assert anime.title == "Test Anime"
    assert anime.translations == {"dub": 1, "sub": 1}
    page = aniworld_episode_page(anime, "dub")
    assert page["episodes"][0]["slug"] == "aniworld:test-anime|dub-s01e002"

    movie = scraper.get_episode(page["episodes"][0]["slug"])
    assert movie.title == "Test Anime S01E02"
    assert movie.provider == "aniworld"
    assert [hoster.name for hoster in movie.hosters] == ["VOE"]
    assert movie.hosters[0].language == "Deutsch Dub"


def test_episode_page_filters_the_selected_language_track():
    anime = AniWorldAnime(
        id="test-anime",
        title="Test",
        episodes=[
            AniWorldEpisode(1, 1, tracks=("dub",)),
            AniWorldEpisode(1, 2, tracks=("sub",)),
            AniWorldEpisode(2, 1, tracks=("dub", "sub")),
        ],
        translations={"dub": 2, "sub": 2},
    )
    page = aniworld_episode_page(anime, "dub")
    assert [(item["season"], item["number"]) for item in page["episodes"]] == [
        (1, 1),
        (2, 1),
    ]


def test_english_aniworld_episode_is_marked_english(monkeypatch):
    from application_services import movie_catalog

    base = "https://aniworld.to/anime/test-anime"
    episode_url = f"{base}/staffel-1/episode-2"
    scraper = AniWorldScraper(
        session=_Session({
            base: _Response(_detail_html()),
            episode_url: _Response(
                b'<li data-lang-key="2" data-link-target="/redirect/english">'
                b"<h4>VOE</h4></li>"
            ),
        })
    )
    slug = "aniworld:test-anime|eng-s01e002"
    movie = scraper.get_episode(slug)
    assert movie.content_language == "en"
    assert movie.hosters[0].language == "Englisch"

    monkeypatch.setattr(movie_catalog.state, "content_languages", {"de"})
    monkeypatch.setattr(movie_catalog, "get_aniworld_scraper", lambda: scraper)
    assert movie_catalog.load_movie_for_slug(slug) is None


def test_aniworld_detail_hides_disabled_english_track(monkeypatch):
    import api.api_discovery_router as discovery

    anime = AniWorldAnime(
        id="test-anime",
        title="Test Anime",
        translations={"dub": 1, "eng": 1},
        latest_tracks=["dub", "eng"],
        episodes=[AniWorldEpisode(1, 1, tracks=("dub", "eng"))],
    )
    monkeypatch.setattr(discovery, "provider_priority", lambda _kind: ["aniworld"])
    monkeypatch.setattr(
        discovery, "state",
        SimpleNamespace(
            content_languages={"de"}, provider_enabled={"anime": ["aniworld"]},
            provider_health=SimpleNamespace(routing_allowed=lambda _p: True), aniworld_lock=threading.RLock(),
            picked=set(),
        ),
    )
    monkeypatch.setattr(
        discovery, "get_aniworld_scraper",
        lambda: SimpleNamespace(get_anime=lambda _id: anime),
    )
    monkeypatch.setattr(
        discovery, "_existing_valid_episode_path", lambda *_args: None,
    )

    detail = asyncio.run(discovery.api_aniworld_detail(
        "test-anime", translation="eng",
    ))

    assert detail["translation"] == "dub"
    assert detail["translations"] == {"dub": 1}
    assert detail["latest_tracks"] == ["dub"]
    assert detail["translation_labels"] == {"dub": "Deutsch Dub"}
    assert detail["episodes"][0]["slug"] == "aniworld:test-anime|dub-s01e001"


def test_aniworld_detail_rejects_english_only_anime_under_german_setting(
    monkeypatch,
):
    import api.api_discovery_router as discovery

    anime = AniWorldAnime(
        id="test-anime", title="Test Anime", translations={"eng": 1},
        episodes=[AniWorldEpisode(1, 1, tracks=("eng",))],
    )
    monkeypatch.setattr(discovery, "provider_priority", lambda _kind: ["aniworld"])
    monkeypatch.setattr(
        discovery, "state",
        SimpleNamespace(content_languages={"de"}, provider_enabled={"anime": ["aniworld"]},
                        provider_health=SimpleNamespace(routing_allowed=lambda _p: True), aniworld_lock=threading.RLock()),
    )
    monkeypatch.setattr(
        discovery, "get_aniworld_scraper",
        lambda: SimpleNamespace(get_anime=lambda _id: anime),
    )

    try:
        asyncio.run(discovery.api_aniworld_detail("test-anime"))
    except HTTPException as exc:
        assert exc.status_code == 404
    else:
        raise AssertionError("English-only anime must not be offered")


def test_catalog_deduplicates_titles_and_exposes_letter_and_genre_facets():
    catalog_html = b"""
    <div id="seriesContainer">
      <div class="genre"><div class="seriesGenreList"><h3>Action</h3></div><ul>
        <li><a href="/anime/stream/black-torch" data-alternative-title="Black Torch, Burakku Tochi">BLACK TORCH</a></li>
        <li><a href="/anime/stream/86-eighty-six">86: Eighty Six</a></li>
      </ul></div>
      <div class="genre"><div class="seriesGenreList"><h3>Drama</h3></div><ul>
        <li><a href="/anime/stream/black-torch">BLACK TORCH</a></li>
      </ul></div>
    </div>
    """
    scraper = AniWorldScraper(
        session=_Session({"https://aniworld.to/animes": _Response(catalog_html)})
    )

    payload = scraper.browse(mode="catalog", letter="B", page=1, limit=24)

    assert payload["total"] == 1
    assert payload["results"][0]["genres"] == ["Action", "Drama"]
    assert payload["results"][0]["alternative_titles"] == [
        "Black Torch",
        "Burakku Tochi",
    ]
    assert payload["facets"]["letters"] == {"#": 1, "B": 1}
    assert payload["facets"]["genres"] == {"Action": 2, "Drama": 1}


def test_visible_catalog_posters_come_directly_from_aniworld(monkeypatch):
    poster_html = b"""
    <div class="seriesCoverBox">
      <img src="data:image/png;base64,placeholder" data-src="/public/img/cover/test-cover.png">
    </div>
    """
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _Response(poster_html)

    monkeypatch.setattr("providers.aniworld.requests.get", fake_get)
    scraper = AniWorldScraper(session=_Session({}))

    posters = scraper.get_posters(["test-anime"])

    assert posters == {
        "test-anime": "https://aniworld.to/public/img/cover/test-cover.png"
    }
    assert calls[0][0] == "https://aniworld.to/anime/test-anime"


def test_compact_aniworld_modes_stop_after_22_titles(monkeypatch):
    scraper = AniWorldScraper(session=_Session({}))
    entries = [AniWorldAnime(id=f"anime-{index}", title=f"Anime {index}") for index in range(30)]
    monkeypatch.setattr(scraper, "_soup", lambda _url: BeautifulSoup("", "html.parser"))
    monkeypatch.setattr(scraper, "_parse_cards", lambda _soup: entries)

    payload = scraper.browse(mode="latest", page=2, limit=22)

    assert payload["page"] == 1
    assert payload["total"] == 22
    assert len(payload["results"]) == 22
    assert payload["has_more"] is False


def test_external_catalog_poster_hosts_are_rejected(monkeypatch):
    monkeypatch.setattr(
        "providers.aniworld.requests.get",
        lambda *_args, **_kwargs: _Response(
            b'<div class="seriesCoverBox"><img data-src="https://example.org/poster.jpg"></div>'
        ),
    )
    scraper = AniWorldScraper(session=_Session({}))

    assert scraper.get_poster("test-anime") == ""


def test_detail_exposes_complete_title_metadata():
    rich_html = b"""
    <section class="SeriesSection"><div class="backdrop" style="background-image:url('/banner.jpg')"></div></section>
    <h1 itemprop="name" data-alternativetitles="Alternativ Eins, Alternativ Zwei"><span>Test Anime</span></h1>
    <span itemprop="startDate">2024</span><span itemprop="endDate">Heute</span>
    <div class="fsk" data-fsk="16"></div><a class="imdb-link" data-imdb="tt123"></a>
    <p data-full-description="Die vollstaendige Beschreibung."></p>
    <div class="seriesCoverBox"><img data-src="/cover.jpg"></div>
    <li itemprop="director"><span itemprop="name">Regie Name</span></li>
    <li itemprop="actor"><span itemprop="name">Stimme Name</span></li>
    <li itemprop="creator"><span itemprop="name">Studio Name</span></li>
    <li itemprop="countryOfOrigin"><span itemprop="name">Japan</span></li>
    <a href="/genre/action" itemprop="genre">Action</a>
    <span itemprop="ratingValue" content="4.5"></span>
    <span itemprop="ratingCount" content="1.234"></span>
    <a href="/anime/stream/test-anime/staffel-1">1</a>
    <table class="seasonEpisodesList"><tbody><tr>
      <td><a href="/anime/stream/test-anime/staffel-1/episode-1">Folge 1</a></td>
      <td class="seasonEpisodeTitle"><strong>Deutscher Titel</strong><span>Original Title</span></td>
      <td><i class="icon VOE" title="VOE"></i></td>
      <td><img class="flag" src="/public/img/german.svg"></td>
    </tr></tbody></table>
    """
    scraper = AniWorldScraper(
        session=_Session(
            {"https://aniworld.to/anime/test-anime": _Response(rich_html)}
        )
    )

    anime = scraper.get_anime("test-anime")

    assert anime.banner_url == "https://aniworld.to/banner.jpg"
    assert anime.description == "Die vollstaendige Beschreibung."
    assert anime.alternative_titles == ["Alternativ Eins", "Alternativ Zwei"]
    assert anime.status == "Laufend"
    assert anime.fsk == "16"
    assert anime.imdb_id == "tt123"
    assert anime.rating == 4.5
    assert anime.rating_count == 1234
    assert anime.country == "Japan"
    assert anime.directors == ["Regie Name"]
    assert anime.cast == ["Stimme Name"]
    assert anime.producers == ["Studio Name"]
    assert anime.episodes[0].original_title == "Original Title"
    assert anime.episodes[0].hosters == ("VOE",)


def test_companion_movies_are_included_as_season_zero_and_resolve():
    base = "https://aniworld.to/anime/test-anime"
    detail_html = _detail_html().replace(
        b"<table",
        b'<a href="/anime/stream/test-anime/filme">Filme</a><table',
        1,
    )
    movie_html = b"""
    <table class="seasonEpisodesList" data-season-id="0"><tbody><tr>
      <td><a href="/anime/stream/test-anime/filme/film-1">Film 1</a></td>
      <td class="seasonEpisodeTitle"><strong>Der Film</strong><span>The Movie</span></td>
      <td><i class="icon VOE" title="VOE"></i></td>
      <td><img class="flag" src="/public/img/german.svg"></td>
    </tr></tbody></table>
    """
    movie_episode_html = b"""
    <li data-lang-key="1" data-link-target="/redirect/movie"><h4>VOE</h4></li>
    """
    scraper = AniWorldScraper(
        session=_Session(
            {
                base: _Response(detail_html),
                f"{base}/filme": _Response(movie_html),
                f"{base}/filme/film-1": _Response(movie_episode_html),
            }
        )
    )

    anime = scraper.get_anime("test-anime")
    page = aniworld_episode_page(anime, "dub", season=0)

    assert page["seasons"][0] == {"season": 0, "label": "Filme", "count": 1}
    assert page["episodes"][0]["kind"] == "movie"
    assert page["episodes"][0]["slug"] == "aniworld:test-anime|dub-s00e001"
    movie = scraper.get_episode(page["episodes"][0]["slug"])
    assert movie.title == "Test Anime S00E001"
    assert movie.url == f"{base}/filme/film-1"
    assert [hoster.name for hoster in movie.hosters] == ["VOE"]


def test_dedicated_aniworld_ui_contains_complete_catalog_and_episode_controls():
    root = Path(__file__).parents[1]
    screen = (root / "web/index.html").read_text(encoding="utf-8") + (
        root / "web/js/features/discovery/aniworld.js"
    ).read_text(encoding="utf-8")
    styles = (root / "web" / "styles" / "aniworld.css").read_text(encoding="utf-8")

    for expected in (
        'id="aniworld-updates-btn"',
        'id="aniworld-catalog-btn"',
        'id="aniworld-letter-filter"',
        'id="aniworld-genre-filter"',
        'id="aniworld-infinite"',
        'id="aniworld-season-options"',
        'id="aniworld-select-all"',
        'id="aniworld-download-count"',
    ):
        assert expected in screen
    for removed in (
        'id="aniworld-prev"',
        'id="aniworld-next"',
        'id="aniworld-episode-prev"',
        'id="aniworld-episode-next"',
        'id="aniworld-episode-status"',
    ):
        assert removed not in screen
    assert "loadNextAniworldPage" in screen
    assert 'id="aniworld-catalog-btn" class="is-active"' in screen
    assert "hydrateAniworldPosters" in screen
    assert 'aniworldBrowse("catalog", 1)' in (
        root / "web" / "js/shell/actions.js"
    ).read_text(encoding="utf-8")
    assert 'episode.kind === "movie"' in screen
    assert "aniworldSelectableEpisodes" in screen
    assert ".aniworld-detail-panel" in styles
    assert ".aniworld-download-bar" in styles
    assert "prefers-reduced-motion" in styles


def test_aniworld_can_return_a_complete_long_running_series_without_episode_pages():
    anime = AniWorldAnime(
        id="lange-serie",
        title="Lange Serie",
        episodes=[
            AniWorldEpisode(1 + (number - 1) // 100, number, tracks=("dub",))
            for number in range(1, 1206)
        ],
    )

    payload = aniworld_episode_page(anime, "dub", page_size=5000)

    assert payload["page"] == 1
    assert payload["page_count"] == 1
    assert payload["total"] == 1205
    assert len(payload["episodes"]) == 1205


def test_subtitle_flag_never_advertises_german_dub():
    soup = BeautifulSoup('''<table class="seasonEpisodesList"><tbody><tr>
      <td><a href="/anime/stream/sailor-moon/staffel-1/episode-1">1</a></td>
      <td><img class="flag" src="/public/img/japanese-german.svg?v=1"></td>
    </tr></tbody></table>''', "html.parser")
    episodes = AniWorldScraper._episodes_from_soup(soup, 1)
    assert episodes[0].tracks == ("sub",)


def test_explicit_aniworld_sub_has_japanese_audio():
    from providers.catalog import selected_source_language_allowed, selected_episode_language
    slug = "aniworld:sailor-moon|sub-s01e001"
    assert selected_episode_language("aniworld", slug) == "ja"
    assert selected_source_language_allowed("aniworld", "ja", {"de"}, slug)
    assert not selected_source_language_allowed("aniworld", "ja", {"de"}, "aniworld:sailor-moon|dub-s01e001")


def test_explicit_sub_download_keeps_audio_contract(monkeypatch):
    import server
    from application_services import movie_catalog, content_language_policy
    monkeypatch.setattr(server.state, "content_languages", {"de"})
    slug = "aniworld:sailor-moon|sub-s01e001"
    from providers.models import FilmpalastMovie, HosterInfo
    movie = FilmpalastMovie("Sailor Moon S01E01", slug, provider="aniworld",
                           content_language="ja",
                           hosters=[HosterInfo("VOE", "https://example.invalid/sub", "Japanisch (deutsche Untertitel)")])
    monkeypatch.setattr(movie_catalog, "get_aniworld_scraper", lambda: SimpleNamespace(get_episode=lambda _slug: movie))
    assert movie_catalog.load_movie_for_slug(slug) is movie
    job = {}
    monkeypatch.setattr(content_language_policy, "_ORIGINAL_ENSURE_QUEUE_JOB", lambda *_args, **_kwargs: job)
    assert content_language_policy._ensure_queue_job(slug, movie)["content_language"] == "ja"

def test_aniworld_v2_home_and_catalog_use_current_routes():
    scraper = AniWorldScraper(session=_Session({
        "https://aniworld.to": _Response(b"""
            <section aria-labelledby="v2-new-title">
              <a class="v2-poster" href="/anime/new-show">
                <img data-src="/media/new.jpg">
                <span class="v2-poster__title" title="New Show">New Show</span>
              </a>
            </section>
            <div id="v2-rank-now">
              <a class="v2-poster" href="/anime/ranked">
                <span class="v2-poster__title" title="Ranked">1. Ranked</span>
              </a>
            </div>
            <a class="le2__row" href="/anime/new-show/staffel-2/episode-3">
              <span class="le2__name-text">New Show</span>
              <span class="lang-chip--sub"><svg><use href="#icon-flag-english"/></svg></span>
            </a>
        """),
        "https://aniworld.to/animes": _Response(b"""
            <ul class="series-list"><li class="series-item" data-search="new show alternative name">
              <a href="/anime/new-show">New Show</a>
            </li></ul>
        """),
    }))
    assert scraper.browse("latest")["results"][0]["id"] == "new-show"
    assert scraper.browse("trending")["results"][0]["title"] == "Ranked"
    assert scraper.browse("updates")["results"][0]["latest_tracks"] == ["eng"]
    assert scraper.browse("catalog")["total"] == 1
    assert scraper.browse("search", query="alternative name")["results"][0]["id"] == "new-show"


def test_current_episode_table_distinguishes_dub_and_subtitle_languages():
    soup = BeautifulSoup("""
        <table class="episode-table"><tr class="episode-row"
               onclick="window.location='/anime/new-show/staffel-1/episode-2'">
            <td><strong class="episode-title-ger">Folge zwei</strong></td>
            <td><span class="lang-chip--dub"><svg><use href="#icon-flag-german"/></svg></span>
                <span class="lang-chip--sub"><svg><use href="#icon-flag-english"/></svg></span></td>
        </tr></table>
    """, "lxml")
    episode, = AniWorldScraper._episodes_from_soup(soup, 1)
    assert (episode.number, episode.title, episode.tracks) == (2, "Folge zwei", ("dub", "eng"))


def test_detail_retries_cloudflare_error_on_current_url(monkeypatch):
    from providers.aniworld import requests

    scraper = AniWorldScraper(session=_Session({}))
    called = []

    def fetch(url):
        called.append(url)
        if len(called) == 1:
            raise requests.RequestException(response=_Response(status_code=520))
        return BeautifulSoup(_detail_html(), "lxml")

    monkeypatch.setattr(scraper, "_soup", fetch)
    anime = scraper.get_anime("test-anime")
    assert anime.episodes
    assert called == ["https://aniworld.to/anime/test-anime"] * 2
