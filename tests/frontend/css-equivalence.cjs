// Compare all existing shell elements against the repository's original CSS.
// Requires an existing Playwright installation, just like browser-smoke.cjs.
const { chromium } = require(process.env.ROYAL_PLAYWRIGHT || "playwright");
const { readFileSync } = require("node:fs");
const { execFileSync } = require("node:child_process");
const { resolve } = require("node:path");
const assert = require("node:assert/strict");
const root = resolve(__dirname, "../..");
// Frozen pre-refactor baseline; HEAD changes as migration commits land.
const baselineRef = process.env.ROYAL_CSS_BASELINE || "7d93908";

(async () => {
  const browser = await chromium.launch({ headless: true, channel: process.env.ROYAL_BROWSER === "chromium" ? undefined : process.env.ROYAL_BROWSER || "msedge" });
  try {
    let baseline = true;
    const context = await browser.newContext();
    let page;
    await context.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.hostname !== "royal.test") return route.abort();
      const path = `web${url.pathname}`;
      if (!path.endsWith(".css")) return route.abort();
      let body;
      try {
        body = baseline && path !== "web/styles/components.css"
          ? execFileSync("git", ["show", `${baselineRef}:${path}`], { cwd: root, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] })
          : readFileSync(resolve(root, path), "utf8");
      } catch { body = readFileSync(resolve(root, path), "utf8"); }
      return route.fulfill({ contentType: "text/css", body });
    });
    const html = readFileSync(resolve(root, "web/index.html"), "utf8")
      .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, "")
      .replace("<head>", '<head><base href="http://royal.test/">');
    const legacyRankingCss = ["web/storage-manager.js", "web/storage-move-jobs.js", "web/taste_v2.js", "web/daily_top_v2.js", "web/store.js"].map(path => {
      const script = execFileSync("git", ["show", `${baselineRef}:${path}`], { cwd: root, encoding: "utf8" });
      return script.match(/style\.textContent = `([\s\S]*?)`;/)?.[1] || "";
    }).join("\n");
    async function rankingFixture(withLegacyStyles) {
      if (withLegacyStyles) {
        // Intentional series subscription redesign has its own artwork,
        // fallback, navigation and mobile coverage. Preserve the comparison
        // for everything outside this narrowly scoped catalog section.
        const catalog = readFileSync(resolve(root, "web/styles/catalog.css"), "utf8");
        await page.addStyleTag({ content: catalog.split("/* Series subscriptions belong")[1].split("/* End series subscription presentation. */")[0].replace(/^.*?\*\//s, "") });

        // The personal rail's intentional layout is covered by home-spotlight-browser.
        const personalLayout = catalog.split("/* Personal recommendations layout. */")[1]
          ?.split("/* End personal recommendations layout. */")[0];
        assert.ok(personalLayout, "Missing scoped personal recommendations layout");
        await page.addStyleTag({ content: personalLayout });

        // The mobile Film-Abos check button now shows a readable label.
        await page.addStyleTag({ content: "@media (max-width: 480px) { #tab-filme .movie-subscriptions .subscriptions-head .btn { font-size: 12px; } }" });
      }
      // Intentional state bug fix, not a new visual baseline: legacy mobile CSS
      // paints the CLOSED menu's hidden scrim over the whole page. Compare the
      // intended closed state; its open-state styles remain unchanged.
      if (withLegacyStyles) {
        await page.addStyleTag({ content: ".nav-menu-scrim[hidden] { display: none !important; }" });
        // Intentional mobile Download Center redesign is verified by download-center-browser.
        // Apply its narrowly scoped presentation rules to both sides, retaining the full
        // frozen comparison for desktop and every element outside the mobile dock.
        const polish = readFileSync(resolve(root, "web/styles/catalog-polish.css"), "utf8");
        await page.addStyleTag({ content: "/* Mobile Download Center:" + polish.split("/* Mobile Download Center:")[1].split("/* ── Royal Transfer Deck")[0] });
      }
      if (withLegacyStyles) await page.evaluate(async () => {
        for (const path of ["movie-releases", "storage-manager", "automation-policy", "subscription-center"]) {
          const link = document.createElement("link"); link.rel = "stylesheet"; link.href = `/styles/${path}.css`;
          const loaded = new Promise(resolve => { link.onload = resolve; link.onerror = resolve; });
          document.head.append(link); await loaded;
        }
      });
      await page.evaluate(({ css, withLegacyStyles }) => {
        if (withLegacyStyles) { const style = document.createElement("style"); style.textContent = css; document.head.append(style); }
        // Remove only the new chart UI from both frozen fixtures so the new mobile
        // header row cannot shift the shell geometry. royal-charts-browser covers it.
        document.querySelectorAll(".royal-charts-controls, #home-top-status, #royal-charts, #royal-chart-detail")
          .forEach(element => element.remove());
        const track = document.getElementById("home-top-track");
        const card = document.createElement("article"); card.className = "home-card is-ranked";
        card.innerHTML = '<span class="home-card-art"><button class="taste-v2-dismiss" type="button">⊘</button><span class="home-card-overlay"><strong>Ranking fixture</strong><span class="daily-top-movement is-up">↑2</span></span></span>';
        track.append(card);
        const language = document.createElement("div"); language.className = "movie-language-choice";
        language.innerHTML = '<section class="movie-language-panel"><span class="movie-language-kicker">DOWNLOADSPRACHE</span><h3>Welche Sprache möchtest du?</h3><p>Fixture</p><div class="movie-language-options"><button class="movie-language-option"><b>🇩🇪</b><span><strong>Deutsch</strong><small>2 Hoster</small></span></button></div><button class="movie-language-cancel">Abbrechen</button></section>';
        document.body.append(language);
      }, { css: legacyRankingCss, withLegacyStyles });
      if (withLegacyStyles) {
        // Apply the intentional mobile polish to both sides. The comparison
        // still protects desktop and every mobile style outside these rules;
        // mobile-layout.cjs checks the new geometry and touch contracts.
        await page.addStyleTag({ content: readFileSync(resolve(root, "web/styles/mobile.css"), "utf8") });
        // The requested Inbox redesign intentionally changes its mobile header.
        // Apply only that marked block after legacy mobile overrides on both
        // sides; inbox-dismissal-browser checks its layout and real controls.
        // All other shell styles remain compared against the frozen baseline.
        const inbox = readFileSync(resolve(root, "web/styles/subscription-center.css"), "utf8");
        const block = inbox.split("/* Inbox removal and compact source presentation. */")[1]
          ?.split("/* End inbox removal presentation. */")[0];
        assert.ok(block, "Missing explicitly scoped Inbox presentation rules");
        await page.addStyleTag({ content: block });
        // New movie-world controls have no frozen counterpart. Apply only their
        // marked styles to both sides; movie-worlds-browser covers the new UI.
        // Keep every existing shell and filter style in the baseline comparison.
        const moviePolish = readFileSync(resolve(root, "web/styles/catalog-polish.css"), "utf8");
        const movieWorlds = moviePolish.split("/* Movie worlds filter presentation. */")[1]
          ?.split("/* End movie worlds filter presentation. */")[0];
        assert.ok(movieWorlds, "Missing explicitly scoped movie worlds presentation rules");
        await page.addStyleTag({ content: movieWorlds });
      }
    }
    const snapshot = () => page.evaluate(() => [...document.querySelectorAll("body, body *")]
      // The frozen baseline protects elements that already existed at 7d93908.
      // The household profile editor and administrator avatar library are new
      // post-baseline components with dedicated browser/API regressions, so
      // neither subtree has a legacy visual state to compare against. Settings
      // are an intentional redesign and likewise must not match frozen styles.
      // Their new top-layer language dialog lives outside the settings tab;
      // language-studio-browser.cjs covers its desktop/mobile layout and flow.
      // First-run onboarding now shares that design; setup-browser.cjs and
      // onboarding-studio-browser.cjs protect its own layout and readiness.
      .filter(element =>
        // The mobile app navigation has its own bounds, focus and visual tests.
        !(innerWidth <= 820 && element.closest(".mobile-tabs"))
        // New provider progress has no frozen visual state; its live layout is tested separately.
        && !element.closest("#series-probe-progress")
        // People did not exist in the frozen shell. Its layout and interaction
        // are covered by people-browser.cjs; navigation remains compared here.
        && !element.closest("#tab-personen")
        // These four personal-watchlist controls have no frozen counterpart.
        // saved-media-browser.cjs checks their layout and profile isolation.
        && !element.matches("#fp-detail-save, #fp-detail-save-note, #series-save, #series-save-note")
        && !element.closest("#household-manage")
        && !element.closest("#account-avatar-card")
        && !element.closest("#tab-einstellungen")
        && !element.closest("#language-setup-dialog")
        // New installation/migration dialog lives outside the settings tab.
        // settings-operation-browser checks its layout, decisions and persistence.
        && !element.closest("#installation-dialog")
        && !element.closest("#setup-wizard")
      )
      .map(element => {
        const style = getComputedStyle(element);
        return [element.id || element.className || element.tagName,
          ...["color", "backgroundColor", "backgroundImage", "borderTopColor", "borderRadius", "boxShadow", "fontSize", "padding", "display", "width", "height"].map(key => style[key])];
      }));
    for (const width of [1440, 390]) {
      if (page) await page.close();
      page = await context.newPage();
      await page.setViewportSize({ width, height: 1000 });
      baseline = true;
      await page.setContent(html, { waitUntil: "networkidle" });
      await rankingFixture(true);
      // Compare settled styles; injected intentional rules can trigger button transitions.
      await page.waitForTimeout(500);
      const before = await snapshot();
      baseline = false;
      await page.close(); page = await context.newPage();
      await page.setViewportSize({ width, height: 1000 });
      await page.setContent(html, { waitUntil: "networkidle" });
      await rankingFixture(false);
      await page.waitForTimeout(500);
      const after = await snapshot();
      const changes = after.flatMap((row, index) => JSON.stringify(row) === JSON.stringify(before[index]) ? [] : [{ element: row[0], before: before[index], after: row }]);
      assert.deepEqual(changes, [], `Computed CSS changed at ${width}px`);
      console.log(JSON.stringify({ width, elements: after.length, equal: true }));
    }
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
