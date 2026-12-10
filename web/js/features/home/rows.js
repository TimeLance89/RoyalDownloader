import { HOME_SPOTLIGHT_SLOTS } from "./layout-model.js";

export function createHomeRows(root, { isLoading, onRendered = () => {}, reconcileHomeRail, homeRailCardSignature, createHomeCard, syncHomeCardContent, enhanceChart }) {
  return function renderHomeRail(trackId, entries, { ranked = false, layout = "rail", wallpaperOnly = false, showEmpty = true } = {}) {
  const track = root.querySelector(`#${CSS.escape(trackId)}`);
  if (!track) return;
  const spotlight = layout === "spotlight" && entries.length >= HOME_SPOTLIGHT_SLOTS;
  track.classList.toggle("is-spotlight-track", spotlight);
  track.classList.toggle("is-personal-compact", layout === "compact" && entries.length > 0);
  if (!entries.length) {
    if (!showEmpty) {
      reconcileHomeRail(track, [], { loop: false });
      return;
    }
    if (!isLoading()) {
      reconcileHomeRail(track, [{ signature: "empty", create: () => {
        const empty = document.createElement("span");
        empty.className = "home-rail-empty";
        empty.textContent = trackId === "home-discovered-track"
          ? "Royal entdeckt weitere passende Titel, sobald dein Geschmacksprofil genügend Hinweise liefert und TMDB erreichbar ist."
          : wallpaperOnly
            ? "Für diese Auswahl sind aktuell keine Querformatbilder verfügbar."
            : "Noch keine Titel aus den aktiven Quellen verfügbar.";
        return empty;
      } }], { loop: false });
      return;
    }
    reconcileHomeRail(track, Array.from({ length: 6 }, (_, index) => ({
      signature: `skeleton:${index}`,
      create: () => {
        const skeleton = document.createElement("span");
        skeleton.className = "home-card-skeleton";
        skeleton.setAttribute("aria-hidden", "true");
        return skeleton;
      },
    })), { loop: false });
    return;
  }
  const visibleEntries = spotlight ? entries.slice(0, HOME_SPOTLIGHT_SLOTS) : entries;
  reconcileHomeRail(track, visibleEntries.map((entry, index) => {
      const eagerCount = ranked ? 5 : 3;
      const variant = spotlight && index === 0 ? "spotlight-lead" : "";
      const rank = ranked ? index + 1 : 0;
      return {
        signature: homeRailCardSignature(entry, rank, variant, wallpaperOnly),
        create: (cycle = 0) => createHomeCard(entry, rank, cycle === 1 && index < eagerCount, variant, { wallpaperOnly }),
        update: (card) => {
          syncHomeCardContent(card, entry, rank);
          if (entry.item?.daily_top) enhanceChart?.(card, entry, rank);
        },
      };
  }), { loop: layout === "rail" && !ranked });
  onRendered(trackId, visibleEntries, { ranked, layout: spotlight ? "spotlight" : "rail", wallpaperOnly });
}
}
