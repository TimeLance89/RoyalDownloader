import { createScope } from "../../core/lifecycle.js";
import { createViewState } from "../../shared/components/view-state.js";
import { movieSubscriptionStatus } from "./movie-model.js";

export function createMovieSubscriptionView(root, { model, subscriptionMonogram, coverCandidates, open: openEntry }) {
  const byId = id => root.querySelector(`#${id}`);
  let rows;
  function render(feedback = "") {
    rows?.dispose(); rows = createScope();
    const container = byId("movie-subscriptions-list");
    if (!container) return;
    const items = model.get().items;
    byId("movie-subscriptions-count").textContent =
      items.length
        ? `${items.length} ${items.length === 1 ? "Film wird" : "Filme werden"} überwacht`
        : "Noch keine Filme überwacht";
    byId("movie-subscriptions-check").disabled = !items.length || model.get().checkRunning;
    byId("movie-subscriptions-check").textContent = model.get().checkRunning ? "Prüfe …" : "Jetzt prüfen";
    container.replaceChildren();
    if (model.get().error || feedback) container.append(createViewState({ state: "error", detail: model.get().error || feedback, className: "subscriptions-empty", retry: () => { if (rows?.active) void model.refresh(); } }));
    if (!model.get().loaded && !items.length) {
      if (!model.get().error) container.append(createViewState({ state: "loading", title: "Film-Abos werden geladen …", className: "subscriptions-empty" }));
      return;
    }
    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "subscriptions-empty";
      const mark = document.createElement("span");
      mark.className = "subscriptions-empty-mark";
      mark.textContent = "＋";
      mark.setAttribute("aria-hidden", "true");
      const copy = document.createElement("span");
      const title = document.createElement("strong");
      title.textContent = "Erstes Film-Abo anlegen";
      const hint = document.createElement("small");
      hint.textContent = "Film öffnen und „Film abonnieren“ wählen.";
      copy.append(title, hint);
      empty.append(mark, copy);
      container.appendChild(empty);
      return;
    }
    for (const entry of items) {
      const card = document.createElement("button");
      card.type = "button";
      card.className = "movie-subscription-card";
      card.dataset.status = entry.status || "current";
      card.setAttribute("aria-label", `Filmdetails zu ${entry.title} öffnen`);

      const poster = document.createElement("span");
      poster.className = "movie-subscription-poster";
      poster.setAttribute("aria-hidden", "true");
      poster.textContent = subscriptionMonogram(entry.title);
      const candidates = coverCandidates(entry.cover_url);
      if (candidates.length) {
        const image = document.createElement("img");
        image.alt = "";
        image.loading = "lazy";
        image.decoding = "async";
        let index = 0;
        rows.listen(image, "error", () => {
          if (++index < candidates.length) image.src = candidates[index];
          else image.remove();
        });
        image.src = candidates[0];
        poster.append(image);
      }

      const copy = document.createElement("span");
      copy.className = "movie-subscription-copy";
      const title = document.createElement("strong");
      title.textContent = entry.title;
      title.translate = false;
      copy.append(title);
      if (entry.year) {
        const year = document.createElement("span");
        year.className = "movie-subscription-year";
        year.textContent = entry.year;
        copy.append(year);
      }
      const status = document.createElement("span");
      status.className = "movie-subscription-status";
      status.textContent = movieSubscriptionStatus(entry);
      card.setAttribute("aria-description", [entry.year, status.textContent].filter(Boolean).join(". "));
      copy.append(status);

      const chevron = document.createElement("span");
      chevron.className = "movie-subscription-chevron";
      chevron.textContent = "›";
      chevron.setAttribute("aria-hidden", "true");
      card.append(poster, copy, chevron);
      rows.listen(card, "click", () => openEntry(entry, card));
      container.appendChild(card);
    }
  }

  return { render, unmount() { rows?.dispose(); rows = null; } };
}
