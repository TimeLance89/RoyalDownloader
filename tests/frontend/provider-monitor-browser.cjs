const assert = require("node:assert/strict");
const { fixture } = require("./performance-fixture.cjs");

(async () => {
  for (const width of [1440, 390, 430]) {
    const mobile = width !== 1440;
    const run = await fixture({ engine: process.env.ROYAL_BROWSER || "chromium", mobile, viewport: { width, height: width === 430 ? 932 : mobile ? 844 : 1000 } });
    const { page, errors } = run;
    const calls = [];
    let config = { enabled: true, auto_repair: true, notify_changes: false, interval_hours: 12, intensity: "standard" };
    let unavailable = false, failSave = false, languageProblem = false, diagnosticOnly = false, diagnosticsUnavailable = false;
    let saveGate = null, compact = false, detailRevision = 1, runtimeFault = false;
    const brief = row => compact ? { ...row, history: [], repairs: [], history_count: row.history.length, repairs_count: row.repairs.length, revision: detailRevision } : row;
    const service = { service_health: "healthy", user_impact: "none", action_required: false,
      coverage: { movies: "healthy", series: "healthy", anime: "healthy" }, active_sources: 1, available_video_services: 1, last_check_at: Date.now() / 1000 - 18 * 60,
      paths: ["de", "en"].map(language => ({ media_type: "anime", language, state: "healthy" })),
      sources: { providers: { filmpalast: { availability: "available", impact: "none", action_required: false } }, hosters: { voe: { availability: "available", impact: "none", action_required: false } } } };
    const provider = {
      provider: "filmpalast", label: "Filmpalast", enabled: true, domain: "filmpalast.to", diagnosis: "healthy", running: false,
      contract: { media_types: ["movies", "series"] }, runtime: { state: "healthy" },
      last_check_at: 1000, next_check_at: 45000, last_success_at: 1000, error_rate_24h: 0, average_duration_ms: 120,
      steps: [{ name: "catalog", sample: "movies", ok: true, code: "ok", duration_ms: 120, http_status: 200 }],
      last_error: "The origin web server returned an invalid or incomplete response to Cloudflare", changed: true, active_repair: "fixture-repair", hosters: [],
      repairs: [{ id: "fixture-repair", state: "active", confidence: "high", previous_profile: {}, profile: { title_selector: "h1.media-heading" }, validation: { known_detail_pages: 5, validated_detail_pages: 5 } }],
      history: [{ timestamp: 1000, event: "probe", diagnosis: "healthy", changed: true }],
    };
    const hoster = {
      reference_count: 0, last_intensity: "full", retry_count: 2,
      hoster: "voe", label: "VOE", diagnosis: "degraded", domains: ["voe.example"], providers: ["filmpalast"], running: false,
      contract: { resolver: "extract_stream_url", capabilities: ["embed", "resolver"], browser_fallback: true, probe_mode: "browser_capable" },
      metrics_24h: { attempts: 15, success_rate: .2, median_resolve_ms: 1250 }, metrics_7d: { attempts: 30, success_rate: .5 },
      steps: [{ name: "reachability", ok: true, code: "ok", duration_ms: 25 }, { name: "redirect", ok: true, code: "ok", duration_ms: null }, { name: "resolver", ok: null, code: "browser_fallback_required", duration_ms: 12 }], history: [{ timestamp: 1000, event: "parser_error" }],
      active_repair: null, repairs: [{ id: "hoster-repair", confidence: "high", state: "available", previous_profile: {}, profile: { player_selector: "script#config", player_json_path: ["player", "sources", 0, "url"] }, validation: { known_detail_pages: 5, validated_detail_pages: 5 } }],
    };
    try {
      await page.route("**/api/hosters/**", async route => {
        const request = route.request(), path = new URL(request.url()).pathname;
        calls.push({ path, method: request.method(), body: request.method() === "GET" ? null : request.postDataJSON() });
        if (path.endsWith("/history")) return route.fulfill({ json: { history: hoster.history } });
        if (path.endsWith("/repairs")) return route.fulfill({ json: { repairs: hoster.repairs } });
        if (path.endsWith("/activate")) { hoster.active_repair = "hoster-repair"; hoster.repairs[0].state = "active"; }
        if (path.endsWith("/rollback")) { hoster.active_repair = null; hoster.repairs[0].state = "rolled_back"; }
        return route.fulfill({ json: { started: true } });
      });
      await page.route("**/api/providers/**", async route => {
        const request = route.request(), path = new URL(request.url()).pathname;
        const body = request.method() === "GET" ? null : request.postDataJSON();
        calls.push({ path, method: request.method(), body });
        if (path.endsWith("/history")) return route.fulfill({ json: { history: provider.history } });
        if (path.endsWith("/repairs")) return route.fulfill({ json: { repairs: provider.repairs } });
        if (path.endsWith("/diagnostics") && diagnosticsUnavailable) return route.fulfill({ status: 502, json: { detail: "Cloudflare token=secret" } });
        if (path.endsWith("/diagnostics")) return route.fulfill({ json: { config, service: diagnosticOnly ? { ...service, service_health: "degraded", user_impact: "unconfirmed", coverage: { ...service.coverage, anime: "unconfirmed" }, paths: [{ media_type: "anime", language: "de", state: "unconfirmed" }] } : languageProblem ? { ...service, service_health: "action_required", user_impact: "blocking", action_required: true, coverage: { ...service.coverage, anime: "action_required" }, paths: service.paths.map(p => ({ ...p, state: p.language === "de" ? "action_required" : "healthy" })) } : unavailable ? { ...service, service_health: "action_required", user_impact: "blocking", action_required: true, coverage: { ...service.coverage, series: "action_required" } } : service, providers: [brief(provider)], hosters: [brief(hoster)], compact, scheduler: { running: true, retrying: runtimeFault }, persistence: { write_failed: runtimeFault }, summary: { healthy: 1 } } });
        if (path.endsWith("/monitor/config")) { if (failSave) return route.fulfill({ status: 502, json: { detail: "The origin web server returned an invalid or incomplete response to Cloudflare token=secret" } }); config = body; if (saveGate) await saveGate; return route.fulfill({ json: config }); }
        if (path.endsWith("/rollback")) { assert.equal(body.confirmed, true); provider.active_repair = null; provider.repairs[0].state = "rolled_back"; }
        if (path.endsWith("/config")) return route.fallback();
        return route.fulfill({ json: { started: true } });
      });
      // Finish the complete settings load before applying the test's provider
      // draft. Its deferred provider initialization must not overwrite the
      // draft while the browser is interacting with the source panel.
      await page.evaluate(() => fixtureApp.settings.settings.initialize());
      if (mobile) {
        await page.locator("#mobile-more-toggle").tap();
        await page.locator('[data-tab="einstellungen"]:visible').tap();
      } else await page.locator("#settings-btn").click();
      await page.locator('[data-settings-open="settings-sources"]:visible').first()[mobile ? "tap" : "click"]();
      const monitor = page.locator("#provider-monitor");
      const command = async (button, path, method = "POST", interaction = "click") => {
        await page.waitForFunction(() => document.querySelector("#provider-monitor").getAttribute("aria-busy") === "false");
        const response = page.waitForResponse(response => new URL(response.url()).pathname === path && response.request().method() === method);
        await button[interaction]();
        await (await response).finished();
        await page.waitForFunction(() => document.querySelector("#provider-monitor").getAttribute("aria-busy") === "false");
      };
      assert.equal(await page.locator("#settings-sources > .settings-card").first().getAttribute("id"), "provider-catalog", "Source catalog comes before availability");
      assert.equal(await page.locator("#settings-sources > .settings-card").nth(1).getAttribute("id"), "provider-monitor");
      const interact = mobile ? "tap" : "click";
      await page.evaluate(() => { fixtureApp.settings.providers.apply({
        movies: ["filmpalast", "sflix"], series: ["serienstream", "sflix"], anime: ["aniworld", "mkissa"],
        enabled_movies: ["filmpalast", "sflix"], enabled_series: ["serienstream", "sflix"], enabled_anime: ["aniworld", "mkissa"],
        content_languages: ["de", "en"], languages: { de: "Deutsch", en: "English" },
        catalog: { filmpalast: { content_language: "de" }, serienstream: { content_language: "de" }, sflix: { content_language: "en" },
          aniworld: { content_language: "de", content_languages: ["de", "en"], language_labels: ["Deutsch", "English"] }, mkissa: { content_language: "en" } },
      }); });
      // Language changes now use the guided setup; monitor routing follows its acknowledgement.
      async function acceptContentLanguages(languages) {
        await page.evaluate(languages => {
          const providers = fixtureApp.settings.providers;
          const current = providers.get();
          providers.apply({ ...current, content_languages: languages,
            enabled_movies: ["filmpalast", "sflix"], enabled_series: ["serienstream", "sflix"],
            enabled_anime: ["aniworld", "mkissa"] });
        }, languages);
      }
      await acceptContentLanguages(["en"]);
      const animeRow = page.locator('#anime-provider-priority [data-provider="aniworld"] input');
      assert.equal(await animeRow.isChecked(), true, "Removing German preserves bilingual AniWorld");
      assert.equal(await animeRow.isEnabled(), true);
      assert.equal(await page.evaluate(() => fixtureApp.core.actions.aniworldNavigationAvailable()), true);
      await acceptContentLanguages(["de"]);
      assert.equal(await animeRow.isChecked(), true, "German-only AniWorld remains selectable");
      assert.equal(await page.locator('#anime-provider-priority [data-provider="mkissa"] input').isEnabled(), false);
      await monitor.locator('[data-monitor="health-title"]').getByText("Alles funktioniert").waitFor();
      assert.equal(await monitor.locator('[data-monitor="technical"]').evaluate(node => node.open), false);
      assert.equal(await monitor.locator('[data-monitor="providers"] details').count(), 0, "Technical rows mount only on demand");
      assert.equal(await monitor.locator('[data-action="all"]').isVisible(), false);
      assert.equal(await monitor.locator('[name="monitor-interval"]').isVisible(), false);
      const plain = await monitor.innerText();
      assert.doesNotMatch(plain, /Resolver|Hoster|Parserfehler|Browser-Fallback|Runtime|Repair Candidate|Cloudflare/);
      assert.match(plain, /Keine Einschränkungen/);
      assert.match(plain, /Aktion erforderlich: Nein/);
      assert.equal(await monitor.locator("table:visible").count(), 0);
      const rect = await monitor.boundingBox();
      await monitor.screenshot({ path: `${require("node:os").tmpdir()}/royal-source-summary-${width}.png` });
      if (mobile) assert.ok(rect.height < 850, `Compact default monitor: ${rect.height}`);
      const coverage = monitor.locator('[data-monitor="coverage"]');
      assert.match(await coverage.innerText(), /Anime.*Verfügbar/s);
      assert.equal(await coverage.locator('.source-language-path').count(), 0, "Healthy language coverage stays compact");
      languageProblem = true;
      await command(monitor.locator('[data-action="save"]'), "/api/providers/monitor/config", "PUT", interact);
      await coverage.getByText("Deutsch: ✕ Nicht verfügbar").waitFor();
      assert.equal(await coverage.getByText("Englisch: ✓ Verfügbar").isVisible(), true);
      assert.equal(await monitor.locator('[data-monitor="technical"]').evaluate(node => node.open), false);
      if (mobile) {
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), true);
        await monitor.screenshot({ path: `${require("node:os").tmpdir()}/royal-source-languages-${width}.png` });
      }
      languageProblem = false;
      await command(monitor.locator('[data-action="save"]'), "/api/providers/monitor/config", "PUT", interact);
      await monitor.locator('[data-monitor="health-title"]').getByText("Alles funktioniert").waitFor();
      assert.equal(await coverage.locator('.source-language-path').count(), 0);
      // AniWorld is the only configured German anime route. Incomplete
      // diagnostics must neither claim an outage nor disable its catalog.
      diagnosticOnly = true;
      await command(monitor.locator('[data-action="save"]'), "/api/providers/monitor/config", "PUT", interact);
      await coverage.getByText("○ Noch nicht bestätigt (Deutsch)").waitFor();
      assert.doesNotMatch(await monitor.innerText(), /Keine verfügbare Quelle|Aktion erforderlich: Ja/);
      await page.route("**/api/aniworld?**", route => route.fulfill({ json: { results: [{ id: "routing-fixture", title: "Routing Fixture", cover_url: "/fixture-art.svg", translations: { dub: 1 } }], page: 1, has_more: false, disabled: false } }));
      const catalogRequest = page.waitForResponse(response => new URL(response.url()).pathname === "/api/aniworld");
      await page.evaluate(() => fixtureApp.core.actions.switchTab("aniworld"));
      assert.equal((await (await catalogRequest).json()).disabled, false);
      await page.locator("#aniworld-results button.aniworld-card").waitFor();
      assert.doesNotMatch(await page.locator("#tab-aniworld").innerText(), /AniWorld ist nicht verfügbar|AniWorld ist pausiert/);
      await page.evaluate(() => fixtureApp.core.actions.switchTab("einstellungen"));
      await monitor.waitFor({ state: "visible" });
      await page.evaluate(() => {
        // Capture the real scoped poll and drive it explicitly below. Do not
        // also leave the 15s timer running: slower WebKit jobs can otherwise
        // refresh/re-render the disclosure exactly while its click is being
        // asserted, turning this deterministic interaction test into a race.
        fixtureApp.settings.providers.settings.unmount();
        const original = window.setInterval;
        window.setInterval = (callback, delay, ...args) => {
          if (delay === 15000) {
            window.sentinelPoll = callback;
            return 0;
          }
          return original(callback, delay, ...args);
        };
        try { fixtureApp.settings.providers.settings.mount(); }
        finally { window.setInterval = original; }
      });
      diagnosticOnly = false;
      failSave = true;
      await command(monitor.locator('[data-action="save"]'), "/api/providers/monitor/config", "PUT", interact);
      await monitor.locator('[data-monitor="status"]').getByText(/nicht übernommen/).waitFor();
      assert.doesNotMatch(await monitor.innerText(), /Cloudflare|token=secret/);
      failSave = false;
      unavailable = true;
      await command(monitor.locator('[data-action="save"]'), "/api/providers/monitor/config", "PUT", interact);
      await monitor.locator('[data-monitor="health-title"]').getByText("Aktion erforderlich").waitFor();
      assert.match(await monitor.locator('[data-monitor="coverage"]').innerText(), /Serien.*Keine verfügbare Quelle/s);
      await monitor.locator('[data-action="details"]')[interact]();
      assert.equal(await monitor.locator('[data-monitor="technical"]').evaluate(node => node.open), true);
      unavailable = false;
      await monitor.locator('details[data-provider="filmpalast"] > summary')[interact]();
      assert.match(await monitor.textContent(), /Gesund/);
      const repairSummary = monitor.locator('[data-panel="filmpalast-repairs"] > summary');
      // The settings page has its own scroll container. WebKit's automatic
      // pointer scroll can leave deeply nested disclosures below its viewport,
      // especially after opening the parent details. Scroll immediately
      // inside the real browser before exercising the same pointer click.
      // Do not force the click or toggle "open" programmatically: the native
      // disclosure default action must still work.
      await repairSummary.evaluate(node => node.scrollIntoView({
        behavior: "instant", block: "center", inline: "nearest",
      }));
      await repairSummary.click();
      // WebKit may finish the click before the native disclosure task. Wait
      // for its default action, then independently check that our bubbling
      // toggle handler preserves the exact panel and repair control.
      await page.waitForFunction(() => document.querySelector('#provider-monitor [data-panel="filmpalast-repairs"]')?.open);
      await monitor.locator('[data-panel="filmpalast-repairs"]').evaluate(node => {
        const button = node.querySelector('[data-action="rollback"]');
        node.dispatchEvent(new Event("toggle", { bubbles: true }));
        assertDisclosureStable(node, button);
        function assertDisclosureStable(panel, control) {
          if (!panel.isConnected || !control.isConnected || !panel.open) throw new Error(`Nested toggle changed repair controls: panelConnected=${panel.isConnected}, controlConnected=${control.isConnected}, open=${panel.open}`);
        }
      });
      await monitor.locator('[data-action="rollback"]:not([data-kind])').click();
      assert.equal(calls.some(call => call.path.endsWith("/rollback")), false);
      await monitor.locator('[data-action="cancel"]').click();
      assert.equal(calls.some(call => call.path.endsWith("/rollback")), false);
      await monitor.locator('[data-action="rollback"]:not([data-kind])').click();
      await command(monitor.locator('[data-action="confirm"]'), "/api/providers/filmpalast/repairs/fixture-repair/rollback");
      await page.waitForFunction(() => !document.querySelector('#provider-monitor [data-action="rollback"]:not([data-kind])'));
      assert.equal(calls.filter(call => call.path.endsWith("/rollback")).length, 1);
      assert.equal(await monitor.locator('[data-panel="filmpalast-repairs"]').evaluate(node => node.open), true);
      await command(monitor.locator('[data-action="probe"]:not([data-kind])'), "/api/providers/filmpalast/probe");
      await page.waitForFunction(() => {
        const button = document.querySelector('#provider-monitor [data-action="probe"]:not([data-kind])');
        return button && !button.disabled;
      });
      await command(monitor.locator('[data-action="full"]:not([data-kind])'), "/api/providers/filmpalast/probe");
      await page.waitForFunction(() => {
        const button = document.querySelector('#provider-monitor [data-action="full"]:not([data-kind])');
        return button && !button.disabled;
      });
      assert.deepEqual(calls.filter(call => call.path.endsWith("/probe")).map(call => call.body.intensity), ["standard", "full"]);
      await monitor.locator('[data-monitor="advanced-settings"] > summary')[interact]();
      await monitor.locator('[name="monitor-interval"]').fill("6");
      await monitor.locator('[name="monitor-intensity"]').selectOption("full");
      await command(monitor.locator('[data-action="save"]'), "/api/providers/monitor/config", "PUT");
      await page.waitForFunction(() => {
        const button = document.querySelector('#provider-monitor [data-action="save"]');
        return button && !button.disabled;
      });
      assert.equal(config.interval_hours, 6);
      assert.equal(config.intensity, "full");
      // Hold a real poll in flight: the mutation must await it and then fetch
      // fresh diagnostics, rather than declaring completion with stale data.
      let releasePoll;
      const heldPoll = new Promise(resolve => { releasePoll = resolve; });
      let firstPoll = true;
      const holdDiagnostics = async route => {
        if (firstPoll) { firstPoll = false; await heldPoll; }
        await route.fallback();
      };
      await page.route("**/api/providers/diagnostics*", holdDiagnostics);
      const diagnosticCount = calls.filter(call => call.path === "/api/providers/diagnostics").length;
      const polling = page.waitForRequest(request => new URL(request.url()).pathname === "/api/providers/diagnostics");
      await page.evaluate(() => sentinelPoll());
      await polling;
      const mutation = page.waitForResponse(response => new URL(response.url()).pathname === "/api/providers/probe-all");
      const completed = command(monitor.locator('[data-action="all"]'), "/api/providers/probe-all");
      await mutation;
      assert.equal(await monitor.getAttribute("aria-busy"), "true", "Mutation waits for overlapping poll");
      releasePoll();
      await completed;
      await page.unroute("**/api/providers/diagnostics*", holdDiagnostics);
      assert.ok(calls.filter(call => call.path === "/api/providers/diagnostics").length >= diagnosticCount + 2, "Mutation refreshes after pending poll");
      await page.waitForFunction(() => {
        const button = document.querySelector('#provider-monitor [data-action="all"]');
        return button && !button.disabled;
      });
      assert.equal(calls.filter(call => call.path.endsWith("/probe-all")).length, 1);
      const hosterTab = monitor.locator('[data-action="tab"][data-tab="hosters"]');
      if (!mobile) {
        await hosterTab.evaluate(node => node.scrollIntoView({ block: "center", behavior: "instant" }));
        const box = await hosterTab.boundingBox();
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        await page.mouse.down();
        const feedback = await monitor.locator('[data-monitor="status"]').textContent();
        assert.ok(feedback, "Completed action retains its feedback");
        await monitor.locator('[data-action="probe"]:not([data-kind])').evaluate(node => { window.polledControl = node; });
        const refreshed = page.waitForResponse(response => new URL(response.url()).pathname === "/api/providers/diagnostics");
        await page.evaluate(() => sentinelPoll());
        await (await refreshed).finished();
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
        assert.equal(await monitor.locator('[data-monitor="status"]').textContent(), feedback, "Polling preserves layout during pointer gesture");
        assert.equal(await page.evaluate(() => polledControl.isConnected), true, "Unchanged polling preserves existing controls");
        await page.mouse.up();
      } else await hosterTab.tap();
      const hosters = monitor.locator('[data-monitor="hosters"]');
      await hosters.waitFor({ state: "visible" });
      await hosters.locator('[data-panel="hoster-voe"] > summary').click();
      assert.match(await monitor.locator('[data-monitor="counts"]').textContent(), /0 von 1 Videoanbietern/);
      assert.match(await hosters.textContent(), /Wartet auf aktuelle Testlinks/);
      assert.match(await hosters.textContent(), /Vollständig.*Testlinks: 0.*Fehlversuche: 2/);
      assert.match(await hosters.textContent(), /Median 1250 ms/);
      assert.match(await hosters.textContent(), /HTTP-Pfad nicht bestätigt/);
      assert.match(await hosters.textContent(), /Browser-Fallback nicht aktiv geprüft/);
      assert.match(await hosters.textContent(), /⚠/);
      assert.doesNotMatch(await hosters.textContent(), /(?:^|\s)0 ms/);
      await command(hosters.locator('[data-action="probe"]'), "/api/hosters/voe/probe");
      await page.waitForFunction(() => {
        const button = document.querySelector('#provider-monitor [data-monitor="hosters"] [data-action="probe"]');
        return button && !button.disabled;
      });
      await command(hosters.locator('[data-action="full"]'), "/api/hosters/voe/probe");
      await page.waitForFunction(() => {
        const button = document.querySelector('#provider-monitor [data-monitor="hosters"] [data-action="full"]');
        return button && !button.disabled;
      });
      assert.deepEqual(calls.filter(call => call.path === "/api/hosters/voe/probe").map(call => call.body.intensity), ["standard", "full"]);
      await hosters.locator('details details > summary').first().click();
      await hosters.locator('[data-action="activate"]').click();
      assert.equal(calls.some(call => call.path.endsWith("/activate")), false);
      await command(monitor.locator('[data-action="confirm"]'), "/api/hosters/voe/repairs/hoster-repair/activate");
      await hosters.locator('[data-action="rollback"]').waitFor();
      assert.equal(calls.filter(call => call.path.endsWith("/activate"))[0].body.confirmed, true);
      await hosters.locator('[data-action="rollback"]').click();
      await command(monitor.locator('[data-action="confirm"]'), "/api/hosters/voe/repairs/hoster-repair/rollback");
      assert.equal(calls.filter(call => call.path === "/api/hosters/voe/repairs/hoster-repair/rollback").length, 1);
      await monitor.locator('[data-action="tab"][data-tab="history"]').click();
      assert.match(await monitor.locator('[data-monitor="history"]').textContent(), /parser_error/);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), true);
      await monitor.locator('[data-monitor="technical"] > summary')[interact]();
      await monitor.locator('[data-monitor="advanced-settings"] > summary')[interact]();
      assert.doesNotMatch(await monitor.innerText(), /Resolver|Hoster|Parserfehler|Browser-Fallback|Runtime|Cloudflare/);
      diagnosticsUnavailable = true;
      await page.evaluate(() => sentinelPoll());
      await monitor.locator('[data-monitor="status"]').getByText(/vorübergehend nicht erreichbar/).waitFor();
      assert.match(await monitor.locator('[data-monitor="status"]').textContent(), /vorübergehend nicht erreichbar/);
      assert.doesNotMatch(await monitor.innerText(), /Cloudflare|token=secret/);
      diagnosticsUnavailable = false;
      await page.evaluate(() => sentinelPoll());
      await page.waitForFunction(() => document.querySelector('#provider-monitor [data-monitor="status"]').textContent === "");
      assert.equal(await monitor.locator('[data-monitor="status"]').textContent(), "", "Recovered polling clears its own error");
      let releaseSave;
      saveGate = new Promise(resolve => { releaseSave = resolve; });
      await monitor.locator('[name="monitor-interval"]').evaluate(input => {
        input.value = "18"; input.dispatchEvent(new Event("input", { bubbles: true }));
      });
      const saving = page.waitForRequest(request => request.url().endsWith("/api/providers/monitor/config"));
      await monitor.locator('[data-action="save"]').evaluate(button => button.click());
      await saving;
      await monitor.locator('[name="monitor-interval"]').evaluate(input => {
        input.value = "36"; input.dispatchEvent(new Event("input", { bubbles: true }));
      });
      releaseSave(); saveGate = null;
      await page.waitForFunction(() => document.querySelector("#provider-monitor").getAttribute("aria-busy") === "false");
      assert.equal(await monitor.locator('[name="monitor-interval"]').inputValue(), "36", "Save acknowledgement must preserve newer edits");
      const retry = page.waitForRequest(request => request.url().endsWith("/api/providers/monitor/config"));
      await monitor.locator('[data-action="save"]').evaluate(button => button.click());
      assert.equal((await retry).postDataJSON().interval_hours, 36);
      await page.waitForFunction(() => document.querySelector("#provider-monitor").getAttribute("aria-busy") === "false");
      // Production uses compact polling: history/repairs load only on demand.
      compact = true; runtimeFault = true;
      provider.active_repair = "fixture-repair";
      provider.repairs[0].state = "active";
      await page.evaluate(() => {
        const technical = document.querySelector('#provider-monitor [data-monitor="technical"]');
        technical.open = false;
        for (const panel of technical.querySelectorAll("details")) panel.open = false;
      });
      await page.evaluate(() => sentinelPoll());
      await monitor.locator('[data-monitor="runtime-health"]').getByText(/konnten nicht gespeichert/).waitFor();
      const historyCalls = () => calls.filter(call => call.path.endsWith("/history")).length;
      const repairCalls = () => calls.filter(call => call.path.endsWith("/repairs")).length;
      assert.equal(historyCalls(), 0);
      assert.equal(repairCalls(), 0);
      await monitor.locator('[data-monitor="technical"] > summary')[interact]();
      await monitor.locator('[data-action="tab"][data-tab="providers"]')[interact]();
      await monitor.locator('details[data-provider="filmpalast"] > summary').getByText(/Reparatur aktiv/).waitFor();
      await monitor.locator('details[data-provider="filmpalast"]').evaluate(node => node.open = true);
      const historyPanel = monitor.locator('[data-panel="filmpalast-history"]');
      await historyPanel.locator('summary')[interact]();
      await historyPanel.locator('li').first().waitFor();
      assert.equal(historyCalls(), 1);
      assert.equal(repairCalls(), 0, "Opening history must not load repair profiles");
      await historyPanel.locator('summary')[interact]();
      await historyPanel.locator('summary')[interact]();
      assert.equal(historyCalls(), 1, "Reopening unchanged history reuses its cache");
      const repairPanel = monitor.locator('[data-panel="filmpalast-repairs"]');
      await repairPanel.locator('summary')[interact]();
      await repairPanel.locator('article').first().waitFor();
      assert.equal(repairCalls(), 1);
      detailRevision++; runtimeFault = false;
      provider.history.push({ timestamp: 2000, event: "fresh_event" });
      await page.evaluate(() => sentinelPoll());
      await historyPanel.getByText(/fresh_event/).waitFor();
      assert.equal(historyCalls(), 2, "Changed history refreshes only while open");
      await page.waitForFunction(() => document.querySelector('#provider-monitor [data-monitor="runtime-health"]').hidden);
      // Exercise durable source incidents with the real inbox module and DOM.
      const incidentCalls = [];
      let incidentRead = false;
      await page.route("**/api/providers/incidents**", async route => {
        incidentCalls.push({ method: route.request().method(), profile: route.request().headers()["x-royal-profile"] });
        if (route.request().method() === "POST") { incidentRead = true; return route.fulfill({ json: { read: true } }); }
        return route.fulfill({ json: { items: [{ id: "source-incident", kind: "hoster", key: "voe", label: "VOE <unsafe>",
          message: "Quellenprüfung benötigt Aufmerksamkeit.", opened_at: 1000, read: incidentRead }] } });
      });
      const inboxResult = await page.evaluate(async () => {
        const { createSourceIssueInbox } = await import("/js/features/notifications/source-issues.js");
        const root = document.createElement("div");
        root.innerHTML = '<button id="notif-bell"></button><span id="notif-badge">2</span><span id="notif-trigger-label"></span><div id="notif-list"></div>';
        let user = { id: "admin-a", role: "admin" }, filter = "all";
        let inbox;
        inbox = createSourceIssueInbox(root, {
          getUser: () => user, getFilter: () => filter, isOpen: () => true,
          onChange: () => { root.querySelector("#notif-badge").textContent = "2"; inbox.render(); },
        });
        inbox.mount(); await inbox.reload();
        const unreadTotal = root.querySelector("#notif-badge").textContent;
        const safeLabel = root.querySelector(".source-issue-group strong").textContent;
        const noInjection = !root.querySelector("unsafe");
        root.querySelector(".source-issue-group [data-source-read]").click();
        while (root.querySelector(".source-issue-group [data-source-read]")) await new Promise(resolve => setTimeout(resolve, 10));
        const readTotal = root.querySelector("#notif-badge").textContent;
        filter = "issue"; inbox.render();
        const readStillVisible = Boolean(root.querySelector(".source-issue-group"));
        filter = "new"; inbox.render();
        const readAbsentFromNew = !root.querySelector(".source-issue-group");
        user = { id: "member", role: "member" }; inbox.render();
        const noMemberLeak = !root.querySelector(".source-issue-group");
        inbox.unmount();
        // A late response after unmount must not resurrect another profile's data.
        let release;
        user = { id: "admin-a", role: "admin" };
        const late = createSourceIssueInbox(root, { getUser: () => user, getFilter: () => "all", isOpen: () => true,
          onChange: () => late.render(), client: { get: () => new Promise(resolve => { release = resolve; }) } });
        late.mount(); const pending = late.reload(); late.unmount();
        release({ items: [{ id: "late", label: "private", message: "private" }] }); await pending;
        return { unreadTotal, safeLabel, noInjection, readTotal, readStillVisible, readAbsentFromNew, noMemberLeak,
          noLateLeak: !root.querySelector(".source-issue-group") };
      });
      assert.deepEqual(inboxResult, { unreadTotal: "3", safeLabel: "VOE <unsafe>", noInjection: true,
        readTotal: "2", readStillVisible: true, readAbsentFromNew: true, noMemberLeak: true, noLateLeak: true });
      assert.ok(incidentCalls.some(call => call.method === "POST" && call.profile === "admin-a"));
      assert.deepEqual(errors, []);
      console.log(`provider monitor ${width}px: diagnostics, probe, config, confirmation and rollback passed`);
    } finally { await run.close(); }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
