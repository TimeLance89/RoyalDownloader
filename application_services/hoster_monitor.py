"""Hoster evidence and repairs owned by the existing Source Sentinel scheduler."""
import hashlib
import statistics
import threading
from urllib.parse import urlsplit

from application_services.hoster_probe import HosterProbe, classify_failure
from application_services.hoster_repair import HosterRepair
from media.hoster_contracts import CONTRACTS, runtime_contract, hoster_key, canary_identity, media_identity, source_contract
from media.provider_monitor_store import HosterStore
from application_services.provider_probe import valid_source_link

MAX_HOSTERS = 64
MAX_CANARIES = 8
CANARY_TTL = 7 * 86400
MAX_SAMPLES = 1024
RUNTIME_OUTAGE_STATES = {"broken", "offline", "blocked"}


def metrics(samples, now, days=1, buckets=None):
    rows = [row for row in samples if now - days * 86400 <= row["timestamp"] <= now]
    successes = sum(row["code"] == "resolve_success" for row in rows)
    attempts = len(rows)
    if buckets is not None:
        counted = [bucket for bucket in buckets if now - days * 86400 <= bucket["timestamp"] <= now]
        attempts = sum(bucket["attempts"] for bucket in counted)
        successes = sum(bucket["successes"] for bucket in counted)
    return {"attempts": attempts, "success_rate": round(successes / attempts, 4) if attempts else None,
            "error_rate": round(1 - successes / attempts, 4) if attempts else None,
            "median_resolve_ms": round(statistics.median(row["duration_ms"] for row in rows), 1) if rows else None}


def health(samples):
    rows = list(samples)
    if not rows:
        return "unknown"
    recent = rows[-20:]
    failed = [row for row in recent if row["code"] not in {"resolve_success", "removed", "recognition_only"}]
    independent = {row["identity"] for row in failed}
    # A sustained recovery on independent titles supersedes an older outage.
    recovered = set()
    for row in reversed(recent):
        if row["code"] in {"removed", "recognition_only"}:
            continue
        if row["code"] != "resolve_success":
            break
        recovered.add(row["identity"])
        if len(recovered) >= 3:
            return "healthy"
    blocked = {row["identity"] for row in failed if row["code"] in {"blocked", "rate_limit"}}
    if len(blocked) >= 3:
        return "blocked"
    if len(independent) >= 3 and any(row["code"] == "needs_attention" for row in failed):
        return "needs_attention"
    success = sum(row["code"] == "resolve_success" for row in recent)
    if len(independent) >= 3 and len(recent) >= 5 and success / len(recent) < .3:
        if all(row["code"] in {"network_error", "timeout"} for row in failed):
            return "offline"
        if any(row["code"] in {"parser_error", "media_invalid"} for row in failed):
            return "broken"
    if failed:
        return "degraded"
    if success >= 3:
        return "healthy"
    return "unknown"


def runtime_health(samples, now):
    return health(row for row in samples if 0 <= now - row["timestamp"] < 86400)


def source_health(name, entry, now):
    """Active evidence cannot claim capabilities that its HTTP path never tested."""
    runtime = [row for row in entry.get("samples", []) if 0 <= now - row["timestamp"] < 86400]
    probes = [row for row in entry.get("probe_evidence", []) if 0 <= now - row["timestamp"] < 86400 and row["code"] not in {"recognition_only", "removed"}]
    providers = set(entry.get("providers", [])) | {row["provider"] for row in probes if row.get("provider")}
    contract = source_contract(name, providers)
    complete = [row for row in probes if row["code"] not in {"browser_fallback_required", "runtime_validation_required"}
                and (row.get("ok") or contract.probe_mode == "http_only" and row.get("probe_complete", True))]
    partial = len(complete) < len(probes)
    # Actual failures of independent production resolves remain authoritative.
    real_state = health(runtime)
    if real_state in RUNTIME_OUTAGE_STATES or real_state == "needs_attention":
        return real_state
    state = health(sorted([*runtime, *complete], key=lambda row: row["timestamp"]))
    return "degraded" if state == "unknown" and partial else state


class HosterMonitor:
    def __init__(self, owner, probe=None):
        self.owner = owner
        self.store = HosterStore(owner.store)
        self.clock = owner.clock
        self.probe = probe or HosterProbe()
        self.repairs = HosterRepair(self.store, self.probe)
        self.lock = threading.RLock()
        self.canaries = {}
        self.inventory = dict(CONTRACTS)
        self.rejected_admissions = 0
        with owner.store.lock:
            entries = owner.store.data["hosters"]
            for key in sorted(entries, key=lambda k: (bool(entries[k].get("active_repair")), self._last_activity(entries[k])), reverse=True):
                if key != "unknown" and hoster_key(key) == key and len(self.inventory) < MAX_HOSTERS:
                    self.inventory[key] = runtime_contract(key)

    @staticmethod
    def _last_activity(entry):
        times = [entry.get(key, 0) for key in ("last_seen_at", "last_check_at", "last_success_at", "last_failure_at")]
        times.extend(row.get("timestamp", 0) for field in ("samples", "history", "probe_evidence") for row in entry.get(field, []))
        return max((value for value in times if isinstance(value, (int, float))), default=0)

    def _admit(self, key, contract):
        """Called under owner then hoster lock; never evict live work/repairs."""
        new = key not in self.inventory
        if key not in self.inventory and len(self.inventory) >= MAX_HOSTERS:
            stale = []
            for candidate in self.inventory:
                if candidate in CONTRACTS or f"hoster:{candidate}" in self.owner.active:
                    continue
                entry = self.store.entry(candidate)
                last = self._last_activity(entry)
                if not entry.get("active_repair") and not entry.get("watchdog", {}).get("incident") and self.clock() - last > CANARY_TTL:
                    stale.append((last, candidate))
            if not stale:
                self.rejected_admissions += 1
                return False
            _, victim = min(stale)
            if not self.owner.store.remove_hoster(victim):
                return False
            self.inventory.pop(victim)
            self.canaries.pop(victim, None)
            self.owner.last_manual.pop(f"hoster:{victim}", None)
        self.inventory[key] = contract
        if new:
            self.rejected_admissions = 0
        return True

    def begin(self, name, url, provider=""):
        if self.owner.stopped or not valid_source_link(url) or len(url) > 8192:
            return
        self.seed(name, url, provider)
        key = hoster_key(name, url)
        if key in self.inventory:
            self.store.record(key, {"event": "resolve_attempt"}, deferred=True)

    def observe(self, name, url, ok, duration_ms=0, provider="", message="", media_url=""):
        if self.owner.stopped or not valid_source_link(url) or len(url) > 8192:
            return
        contract = runtime_contract(name, url)
        key = contract.hoster
        now = self.clock()
        # Do not persist token-bearing URLs, paths, titles or response bodies.
        identity = canary_identity(url)
        domain = urlsplit(url).hostname.lower()
        code = "resolve_success" if ok else classify_failure(message)
        with self.owner.lock, self.lock:
            if not self._admit(key, contract):
                return
            entry = self.store.entry(key)
            samples = [row for row in entry.get("samples", []) if now - row["timestamp"] <= 7 * 86400]
            row = {"timestamp": now, "code": code, "identity": identity, "duration_ms": min(300000, max(0, round(duration_ms, 1)))}
            if ok and media_url:
                row["media_signature"] = media_identity(media_url)
            samples.append(row)
            samples = samples[-MAX_SAMPLES:]
            buckets = [bucket for bucket in entry.get("runtime_buckets", []) if now - bucket["timestamp"] < 7 * 86400]
            minute = int(now // 60) * 60
            if buckets and buckets[-1]["timestamp"] == minute:
                bucket = buckets[-1]
            else:
                bucket = {"timestamp": minute, "attempts": 0, "successes": 0}
                buckets.append(bucket)
            bucket["attempts"] += 1
            bucket["successes"] += int(ok)
            providers = sorted(set(entry.get("providers", [])) | ({provider} if provider in self.owner.enabled() else set()))[:15]
            state = source_health(key, {**entry, "samples": samples, "providers": providers}, now)
            domains = sorted(set(entry.get("domains", [])) | {domain})[:16]
            self.store.update(key, deferred=True, samples=samples, runtime_buckets=buckets[-10081:], diagnosis=state, health_evidence_version=2, providers=providers, domains=domains,
                              last_success_at=now if ok else entry.get("last_success_at", 0),
                              last_failure_at=now if not ok else entry.get("last_failure_at", 0), last_error="" if ok else code)
            self.store.record(key, {"event": code, "duration_ms": row["duration_ms"]}, deferred=True)
            if ok:
                self.seed(name, url, provider, proven=True, media_signature=media_identity(media_url))
            if entry.get("active_repair"):
                repair = next(item for item in entry.get("repairs", []) if item["id"] == entry["active_repair"])
                after = [row for row in samples if row["timestamp"] >= repair.get("activated_at", now)]
                failures = {row["identity"] for row in after if row["code"] != "resolve_success"}
                if len(after) >= 5 and len(failures) >= 3 and sum(row["code"] == "resolve_success" for row in after) / len(after) < .5:
                    self.repairs.rollback(key, repair["id"], "runtime_success_rate_regressed")
                    self.store.update(key, diagnosis="needs_attention")
                    self.owner.watchdog.result(key, kind="hoster", rollback=True)
                    self.owner._notify(key, "repair_rolled_back", "hoster")
            if state != entry.get("diagnosis") and state in {"broken", "offline", "blocked", "healthy"}:
                self.owner._notify(key, state, "hoster")
            runtime_state = runtime_health(samples, now)
            if runtime_state in RUNTIME_OUTAGE_STATES and not entry.get("watchdog", {}).get("incident"):
                if not entry.get("next_check_at") or entry["next_check_at"] > now + 330:
                    self.schedule(key, 300)
                    self.owner.wake.set()
            self.owner.watchdog.result(
                key, kind="hoster",
                confirmed_failure=runtime_state in RUNTIME_OUTAGE_STATES
                and not entry.get("watchdog", {}).get("incident"),
                recovered=ok and runtime_state == "healthy",
            )

    def seed(self, name, url, provider="", proven=False, media_signature="", *, batch=None, intensity=None):
        if not valid_source_link(url) or len(url) > 8192:
            return
        key, now = hoster_key(name, url), self.clock()
        # Provider redirects must be resolved by their owner, not tested as embeds.
        from providers.catalog import PROVIDER_CATALOG
        hostname = urlsplit(url).hostname.lower()
        if any(hostname == domain or hostname.endswith("." + domain) for definition in PROVIDER_CATALOG.values() for domain in definition.domains):
            return
        with self.owner.lock, self.lock:
            if not self._admit(key, runtime_contract(name, url)):
                return
            entry = self.store.entry(key, ("providers", "domains", "last_seen_at"))
            domains = sorted(set(entry.get("domains", [])) | {hostname})[:16]
            providers = sorted(set(entry.get("providers", [])) | ({provider} if provider in self.owner.enabled() else set()))[:15]
            if domains != entry.get("domains") or providers != entry.get("providers") or now - entry.get("last_seen_at", 0) >= 60:
                fields = {"domains": domains, "providers": providers, "last_seen_at": now}
                if providers != entry.get("providers"):
                    evidence = self.store.entry(key, ("samples", "probe_evidence"))
                    fields.update(diagnosis=source_health(key, {**evidence, "providers": providers}, now), health_evidence_version=2)
                self.store.update(key, deferred=True, **fields)
            identity = canary_identity(url)
            rows = [row for row in self.canaries.get(key, []) if now - row["seen_at"] <= CANARY_TTL]
            prior = next((row for row in rows if row["identity"] == identity), {})
            # Restore proof only for the same freshly rediscovered embed. URLs
            # stay in memory; persisted success evidence contains hashes only.
            if not prior:
                evidence = self.store.entry(key, ("samples",)).get("samples", [])
                prior = next(({"proven": True, "media_signature": row["media_signature"]} for row in reversed(evidence)
                              if row.get("identity") == identity and row.get("code") == "resolve_success"
                              and row.get("media_signature") and 0 <= now - row["timestamp"] <= CANARY_TTL), {})
            rows = [row for row in rows if row["identity"] != identity]
            rows.append({"url": url, "identity": identity, "seen_at": now, "proven": proven or prior.get("proven", False), "provider": provider, "media_signature": media_signature or prior.get("media_signature", "")})
            rows.sort(key=lambda row: (row["proven"], row["seen_at"]))
            self.canaries[key] = rows[-MAX_CANARIES:]
            if batch is not None and f"hoster:{key}" not in self.owner.active:
                schedule = self.store.entry(key, ("requested_intensity", "last_check_at"))
                if not schedule.get("requested_intensity") and (schedule.get("last_check_at") or 0) < batch:
                    self.store.update(key, requested_intensity=intensity, next_check_at=now)
                    self.owner.wake.set()

    def candidates(self, key):
        with self.lock:
            rows = [row.copy() for row in self.canaries.get(key, []) if self.clock() - row["seen_at"] <= CANARY_TTL]
            self.canaries[key] = rows
            return sorted(rows, key=lambda row: (row["proven"], row["seen_at"]), reverse=True)

    def check(self, key, intensity="standard", generation=None):
        previous = self.store.entry(key)
        canaries = self.candidates(key)
        # Keep proven references first on ties, rotate through the entire pool.
        last_test = {row["identity"]: row["timestamp"] for row in previous.get("probe_evidence", [])}
        canaries.sort(key=lambda row: last_test.get(row["identity"], 0))
        result = self.probe.run(key, intensity, self.repairs.profile(key), canaries)
        with self.owner.lock:
            if self.owner.stopped or generation is not None and generation != self.owner.generation:
                return
            # A production resolve may have completed while the HTTP check ran.
            previous = self.store.entry(key)
            now = self.clock()
            evidence = [{**row, "timestamp": now, "code": "resolve_success" if row["ok"] else row["code"]}
                        for row in result["details"]]
            accumulated = [row for row in previous.get("probe_evidence", []) if now - row["timestamp"] < 86400]
            accumulated = (accumulated + evidence)[-30:]
            state = source_health(key, {**previous, "probe_evidence": accumulated}, now)
            self.store.update(key, diagnosis=state, health_evidence_version=2, steps=result["steps"],
                              last_check_at=now, last_intensity=intensity, requested_intensity=None,
                              probe_evidence=accumulated)
        self.store.record(key, {"event": "sentinel_probe", "diagnosis": state, "tested": len(evidence), "successful": sum(row["ok"] for row in result["details"])})
        for row in result["details"]:
            if row["ok"]:
                reference = next(ref for ref in canaries if ref["identity"] == row["identity"])
                self.seed(key, reference["url"], reference.get("provider", ""), proven=True, media_signature=row.get("media_signature", ""))
        canaries = self.candidates(key)[:5]
        requested = previous.get("requested_repair")
        if requested:
            repair = next((item for item in previous.get("repairs", []) if item["id"] == requested), None)
            if repair:
                profile, validation = self.repairs.validate(key, repair["profile"], result, canaries)
                if self.owner.stopped or generation is not None and generation != self.owner.generation:
                    return
                repair.update(profile=profile, validation=validation, confidence="high" if validation["shadow_passed"] else "low", state="available" if validation["shadow_passed"] else "needs_attention")
                self.store.update(key, repairs=previous["repairs"], requested_repair=None)
                if validation["shadow_passed"]:
                    self.repairs.activate(key, requested)
                    self.store.update(key, diagnosis="repairing")
        elif not previous.get("active_repair") and intensity != "light":
            proposals = self.repairs.propose(key, result, canaries)
            if self.owner.stopped or generation is not None and generation != self.owner.generation:
                return
            if proposals:
                proposal = proposals[0]
                if proposal["confidence"] == "high" and self.store.config()["auto_repair"]:
                    self.repairs.activate(key, proposal["id"])
                    self.store.update(key, diagnosis="repairing")
                else:
                    self.store.update(key, diagnosis="repair_available" if proposal["confidence"] == "high" else "needs_attention")
        meaningful = [row for row in evidence if row["code"] not in {
            "removed", "recognition_only", "browser_fallback_required", "runtime_validation_required", "budget_exhausted"
        } and (row.get("ok") or row.get("probe_complete", False))]
        self.owner.watchdog.result(key, kind="hoster",
                                   confirmed_failure=runtime_health(previous.get("samples", []), self.clock())
                                   in RUNTIME_OUTAGE_STATES and not previous.get("watchdog", {}).get("incident"),
                                   failed=bool(meaningful) and not any(row.get("ok") for row in meaningful),
                                   recovered=state == "healthy" and sum(bool(row.get("ok")) for row in meaningful) >= 3)
        diagnosis = self.store.entry(key, ("diagnosis",)).get("diagnosis", "unknown")
        delay = 300 if diagnosis == "repairing" else self.owner.watchdog.retry_delay(key, "hoster")
        self.schedule(key, delay)
        diagnosis = self.store.entry(key, ("diagnosis",)).get("diagnosis", "unknown")
        if diagnosis != previous.get("diagnosis") and diagnosis in {"broken", "offline", "blocked", "repairing", "repair_available", "needs_attention"}:
            self.owner._notify(key, diagnosis, "hoster")

    def schedule(self, key, delay=None):
        jitter = int(hashlib.sha256(key.encode()).hexdigest()[:6], 16) % 900
        self.store.update(key, next_check_at=self.clock() + (delay if delay is not None else self.store.config()["interval_hours"] * 3600) + (jitter if delay is None else jitter % 30))

    def penalty(self, name, url=""):
        key = hoster_key(name, url)
        entry = self.store.entry(key, ("diagnosis", "last_check_at", "last_success_at", "last_failure_at", "health_evidence_version"))
        observed = max(entry.get(field, 0) or 0 for field in ("last_check_at", "last_success_at", "last_failure_at"))
        state = entry.get("diagnosis", "unknown") if 0 <= self.clock() - observed < 86400 else "unknown"
        if entry.get("health_evidence_version") != 2 and state in {"broken", "offline", "blocked"}:
            # Old persisted HTTP-only false positives are corrected on upgrade,
            # without waiting for a new canary or changing any repair profile.
            state = source_health(key, self.store.entry(key, ("samples", "probe_evidence", "providers")), self.clock())
        return {"broken": -100, "offline": -100, "blocked": -80, "degraded": -20, "needs_attention": -40}.get(state, 0)

    def diagnostics(self, *, details=True):
        rows = []
        with self.lock:
            contracts = sorted(self.inventory.items())
        for key, contract in contracts:
            entry = self.store.entry(key) if details else self.store.summary_entry(key)
            contract = source_contract(key, entry.get("providers", []))
            diagnosis = entry.get("diagnosis", "unknown")
            if entry.get("health_evidence_version") != 2 and diagnosis in {"broken", "offline", "blocked"}:
                diagnosis = source_health(key, entry, self.clock())
            steps = entry.get("steps", [])
            if contract.probe_mode != "http_only":
                limitation = "browser_fallback_required" if contract.browser_fallback else "runtime_validation_required"
                steps = [{**step, "ok": None, "code": limitation} if step["name"] in {"player", "resolver", "media_result"} and step["code"] == "parser_error" else step for step in steps]
            samples = entry.get("samples", [])
            rows.append({"hoster": key, "label": key, "contract": contract.public_dict(), "diagnosis": diagnosis,
                         "domains": entry.get("domains", []), "providers": entry.get("providers", []), "running": f"hoster:{key}" in self.owner.active,
                         "metrics_24h": metrics(samples, self.clock(), buckets=entry.get("runtime_buckets")), "metrics_7d": metrics(samples, self.clock(), 7, entry.get("runtime_buckets")),
                         **{field: entry.get(field, [] if field in {"steps", "history", "repairs"} else None) for field in ("last_check_at", "next_check_at", "last_success_at", "last_failure_at", "last_error", "steps", "history", "repairs", "active_repair")}})
            rows[-1]["steps"] = steps
            rows[-1].update(reference_count=len(self.candidates(key)), last_intensity=entry.get("last_intensity"),
                            retry_count=entry.get("watchdog", {}).get("failures", 0),
                            revision=entry.get("revision", 0),
                            history_count=len(entry.get("history", [])) if details else entry["history_count"],
                            repairs_count=len(entry.get("repairs", [])) if details else entry["repairs_count"])
        return rows
