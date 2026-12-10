"""Identity matching and stable ordering for series catalog entries."""

from providers.models import FilmpalastSeriesResult


def claim_identity(identity: tuple, claimed: set[tuple]) -> bool:
    """Reserve an identity; return whether it is already visible."""
    if identity in claimed:
        return True
    if len(identity) != 3 or identity[0] != "series":
        claimed.add(identity)
        return False

    _kind, title_key, year = identity
    unknown = ("series", title_key, "")
    known = {
        item for item in claimed
        if len(item) == 3 and item[0] == "series" and item[1] == title_key and item[2]
    }
    if year and unknown in claimed:
        # Refine the first yearless match while keeping later remakes distinct.
        claimed.remove(unknown)
        claimed.add(identity)
        return True
    if not year and len(known) == 1:
        return True
    claimed.add(identity)
    return False


def interleave_lists(
    *lists: list[FilmpalastSeriesResult],
) -> list[FilmpalastSeriesResult]:
    """Interleave signal lists while removing duplicate source identities."""
    merged: list[FilmpalastSeriesResult] = []
    seen: set[str] = set()
    longest = max((len(items) for items in lists), default=0)
    for index in range(longest):
        for items in lists:
            if index >= len(items):
                continue
            result = items[index]
            key = str(result.base_slug or result.sample_slug or result.sample_url or result.title)
            if key in seen:
                continue
            seen.add(key)
            merged.append(result)
    return merged


def result_identity(
    result: FilmpalastSeriesResult,
    provider: str,
    years_by_title: dict[str, set[str]],
    title_key: str,
) -> tuple:
    if not title_key:
        return ("source", provider, str(result.base_slug or result.sample_slug or result.sample_url))
    year = str(result.year or "").strip()
    known_years = years_by_title.get(title_key, set())
    if not year and len(known_years) == 1:
        year = next(iter(known_years))
    return ("series", title_key, year)


def search_rank(result: FilmpalastSeriesResult, wanted: str, title_key: str, display_title: str) -> tuple:
    exact = title_key == wanted
    return (
        not exact,
        not result.year,
        -int(result.year) if exact and result.year.isdecimal() else 0,
        wanted not in title_key,
        abs(len(title_key) - len(wanted)),
        display_title.casefold(),
    )
