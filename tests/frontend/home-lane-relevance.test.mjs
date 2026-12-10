import { test } from "node:test";
import assert from "node:assert/strict";
import { createHomeLanes } from "../../web/js/features/home/lanes.js";

function fixture(profile, items, preferred = [], hero = [], personalDiscoveries = []) {
  const asEntry = item => ({ kind: "movie", item });
  const key = entry => `${entry.kind}:${entry.item.slug}`;
  const getData = () => ({
    newMovies: items, topMovies: [], cinemaMovies: [], discoveryMovies: [],
    trendingSeries: [], newSeries: [], discoverySeries: [], personalDiscoveries: personalDiscoveries.map(asEntry),
  });
  return createHomeLanes({ querySelector: () => null }, {
    allowedHomeEntries: entries => entries.filter(entry => !profile.blocked_items?.includes(key(entry))),
    uniqueHomeEntries: entries => [...new Map(entries.map(entry => [key(entry), entry])).values()],
    homeMovieEntry: asEntry, homeSeriesEntry: item => ({ kind: "series", item }),
    interleaveHomeEntries: (a, b) => [...a, ...b], loadDiscoveryProfile: () => profile,
    stableDailyOrder: entries => entries, homeEntryMedia: entry => entry.item, homeEntryKey: key,
    homeContentKeys: entry => [key(entry)], homeTopEntries: () => [],
    stableDiscoveryHash: () => 0, localDateKey: () => "2026-10-19",
    homeHeroCandidates: () => hero.map(asEntry), homePersonalizedEntries: () => preferred.map(asEntry),
    currentHomeLayout: () => ({ rail_order: [], hidden_rails: [] }),
    mediaJellyfinStatus: () => "", getJellyfinStatus: () => "", getData,
    discoveryV2ExposurePenalty: () => 0,
  });
}

test("Explore's fallback never reintroduces explicitly rejected genres", () => {
  const profile = { genres: { Action: 9, Horror: -15 }, recent: [] };
  const items = [
    { slug: "a", genres: ["Action"], rating: 7.8 },
    { slug: "h", genres: ["Horror"], rating: 8.5 },
    { slug: "d", genres: ["Drama"], rating: 7.2 },
  ];
  const result = fixture(profile, items).homeExploreEntries();
  assert.equal(result[0].item.slug, "d");
  assert.ok(!result.some(entry => entry.item.slug === "h"));
});

test("Hidden gems prefer genuine personal matches over marginal ratings", () => {
  const profile = { genres: { Mystery: 10 }, recent: [] };
  const liked = { slug: "liked", genres: ["Mystery"], rating: 7.3 };
  const generic = { slug: "generic", genres: ["Comedy"], rating: 8.0 };
  const result = fixture(profile, [generic, liked], [liked]).homeGemEntries();
  assert.equal(result[0].item.slug, "liked");
});

test("Genre and hidden-gem rails also suppress rejected genres", () => {
  const profile = { genres: { Action: 9, Horror: -15 }, recent: [] };
  const items = [
    { slug: "action", genres: ["Action"], rating: 7.0 },
    { slug: "horror", genres: ["Horror"], rating: 9.9 },
    { slug: "drama", genres: ["Drama"], rating: 7.6 },
  ];
  const lanes = fixture(profile, items);
  assert.ok(!lanes.homeGenreEntries().some(entry => entry.item.slug === "horror"));
  assert.ok(!lanes.homeGemEntries().some(entry => entry.item.slug === "horror"));
});

test("Personal fills its seven slots with distinct ranked wallpapers after other rails claim them", () => {
  const preferred = Array.from({ length: 8 }, (_, index) => ({
    slug: String(index), backdrop_url: index ? "/backdrop.jpg" : "",
  }));
  const lanes = fixture({ genres: {}, recent: [] }, preferred, preferred, preferred.slice(1, 7));
  assert.deepEqual(lanes.homeDiscoveryLanes().personal.map(({ item }) => item.slug),
    ["7", "1", "2", "3", "4", "5", "6"]);
});

test("Three landscapes are supplemented by ranked posters and personal TMDB matches", () => {
  const local = Array.from({ length: 5 }, (_, i) => ({
    slug: `local-${i}`, backdrop_url: i < 3 ? "/wallpaper.jpg" : "", cover_url: "/poster.jpg",
  }));
  const discoveries = [local[0], ...["blocked", "first", "second", "third"].map(slug => ({
    slug, cover_url: "/tmdb-poster.jpg",
  }))];
  const lanes = fixture({ genres: {}, blocked_items: ["movie:blocked"] }, local, local, [], discoveries)
    .homeDiscoveryLanes();
  assert.equal(lanes.personalSpotlight, false);
  assert.deepEqual(lanes.personal.map(({ item }) => item.slug), [...local.map(({ slug }) => slug), "first", "second"]);
  assert.deepEqual(lanes.discovered.map(({ item }) => item.slug), ["third"]);
});

test("An incomplete personal lineup does not take titles from Discovery", () => {
  const local = [{ slug: "local", backdrop_url: "/wallpaper.jpg" }];
  const discoveries = [{ slug: "discovery", cover_url: "/poster.jpg" }];
  const lanes = fixture({ genres: {} }, local, local, [], discoveries).homeDiscoveryLanes();
  assert.deepEqual(lanes.personal, []);
  assert.deepEqual(lanes.discovered.map(({ item }) => item.slug), ["discovery"]);
});
