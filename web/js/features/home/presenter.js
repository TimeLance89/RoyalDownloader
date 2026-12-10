import { withHomeRender } from "./render-pass.js";

export function createHomePresenter(root, {
  getData, rememberAllHomeRailScroll, localDateKey, loadDiscoveryProfile, favoriteDiscoveryGenre,
  applyHomeLayout, currentHomeLayout, renderHomeHero, homeDiscoveryLanes, homeRailDefinition,
  renderHomeRail, scheduleHomeHeroRotation, homeAllEntries, beforeShuffle, animateShuffle, resetHero, homeTopEntries,
}) {
  const data = { discoveryDay: "", discoveryShuffle: 0, rendered: false };
  const byId = id => root.querySelector(`#${id}`);
  function renderTop(entries = homeTopEntries()) {
    if (currentHomeLayout().hidden_rails.includes("top")) return;
    const definition = homeRailDefinition("top");
    renderHomeRail(definition.trackId, entries, { ranked: true, showEmpty: false });
  }
  function shuffleHomeDiscovery() {
    beforeShuffle();
    data.discoveryShuffle = Number(data.discoveryShuffle || 0) + 1;
    resetHero();
    renderHome();
    animateShuffle();
  }

  function renderHome({ force = false, navigation = false } = {}) {
    return withHomeRender(() => paintHome({ force, navigation }));
  }
  function paintHome({ force = false, navigation = false } = {}) {
    // Data/taste/layout updates still render normally. A warm mobile tab switch
    // reuses its existing cards instead of reconciling the entire catalog in a tap.
    if (navigation && !force && data.rendered && data.discoveryDay === localDateKey()
        && root.ownerDocument?.defaultView?.matchMedia?.("(max-width: 820px)").matches) {
      if (currentHomeLayout().hero_visible) scheduleHomeHeroRotation();
      return;
    }
    rememberAllHomeRailScroll();
    data.discoveryDay = localDateKey();
    const profile = loadDiscoveryProfile();
    const favoriteGenre = favoriteDiscoveryGenre(profile);
    const personalTitle = byId("home-movies-title");
    const genreTitle = byId("home-genre-title");
    const genreEyebrow = byId("home-genre-eyebrow");
    if (personalTitle) {
      personalTitle.textContent = profile.interactions >= 2 ? "Für dich ausgewählt" : "Heute für dich";
    }
    if (genreTitle) {
      genreTitle.textContent = favoriteGenre ? `Weil dir ${favoriteGenre} gefällt` : "Genres zum Entdecken";
    }
    if (genreEyebrow) {
      genreEyebrow.textContent = favoriteGenre ? "Aus deinen Klicks und Downloads" : "Zum Kennenlernen";
    }
    const programNote = byId("home-program-note");
    if (programNote) {
      programNote.textContent = favoriteGenre
        ? `Neue Blickwinkel rund um ${favoriteGenre} – ohne dieselben Titel in jeder Reihe.`
        : "Filme und Serien aus verschiedenen Richtungen – ohne dieselben Titel in jeder Reihe.";
    }
    applyHomeLayout();
    if (getData().refreshing && data.rendered && !force) return;
    if (currentHomeLayout().hero_visible) renderHomeHero();
    const lanes = homeDiscoveryLanes();
    const hidden = new Set(currentHomeLayout().hidden_rails);
    currentHomeLayout().rail_order.forEach((railId) => {
      const disabledDiscovery = railId === "discovered" && getData().personalDiscoveryDisabled;
      if (disabledDiscovery) {
        const section = root.querySelector('[data-home-rail="discovered"]');
        section?.classList.add("home-layout-hidden");
        section?.setAttribute("aria-hidden", "true");
      }
      if (hidden.has(railId) || disabledDiscovery) return;
      if (railId === "saved") return; // independently fetched, profile-scoped Merkliste
      if (railId === "top") return renderTop(lanes.top);
      const definition = homeRailDefinition(railId);
      if (!definition) return;
      const personal = railId === "personal";
      renderHomeRail(definition.trackId, lanes[railId] || [], {
        ranked: Boolean(definition.ranked),
        layout: personal && !lanes.personalSpotlight ? "compact" : definition.layout || "rail",
        wallpaperOnly: Boolean(definition.wallpaperOnly && lanes.personalSpotlight),
        showEmpty: !personal,
      });
    });
    if (currentHomeLayout().hero_visible) scheduleHomeHeroRotation();
    if (!getData().loading && homeAllEntries().length) data.rendered = true;
  }
  return { get: () => data, render: renderHome, renderTop, shuffle: shuffleHomeDiscovery, invalidate() { data.rendered = false; } };
}
