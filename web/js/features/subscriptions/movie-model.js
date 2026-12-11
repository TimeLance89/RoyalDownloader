export function movieSubscriptionFor(items, slug, movie) {
  const tmdbId = String(movie?.tmdb_id || "").trim();
  const identity = tmdbId && items.find(entry => String(entry.tmdb_id || "") === tmdbId);
  return identity || items.find(entry => (
    !tmdbId || !entry.tmdb_id
  ) && (entry.source_slug || entry.key) === slug) || null;
}

export function movieSubscriptionStatus(entry) {
  if (entry.status === "watched_deleted") return "Gesehen · gelöscht";
  if (entry.cleanup_last_error) return entry.cleanup_last_error;
  if (entry.queued_initial_download) return "Erstdownload im Downloadplan";
  if (entry.status === "waiting_source") return "Wartet auf eine Quelle";
  if (entry.status === "waiting_window") return "Quelle gefunden · wartet auf Downloadfreigabe";
  if (entry.status === "queued") return `Upgrade ${entry.upgrade_available_quality || ""} in Queue`.trim();
  if (entry.status === "failed") return entry.last_error || "Prüfung fehlgeschlagen";
  if (entry.status === "upgrade") return `${entry.upgrade_available_quality || "Besser"} verfügbar`;
  const current = entry.current_quality || (
    entry.current_quality_rank ? `${entry.current_quality_rank}p` : "Noch keine Fassung"
  );
  return `${current} · Ziel ${entry.target_quality_label || "Beste Qualität"}`;
}
