"""Decide which search results to grab.

1. Drop results that are already owned, don't match the query or fail a filter.
2. Group what is left by identity (episode, season, movie, ...) and keep only the
   best-quality release of each, never one that overlaps something already owned.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from .jackett import TorrentResult
from .parsing import (
    QuerySpec,
    Release,
    parse_release,
    season_episode_matches,
    split_year,
    term_list,
    term_matches,
    title_matches,
)


@dataclass(slots=True)
class Filters:
    mode: str = "all"                 # 'all' = backfill everything; 'new' = only published after `since`
    since: datetime | None = None
    resolution: str | None = None
    min_seeders: int = 0
    max_size_gb: float | None = None
    must_contain: str = ""
    must_not_contain: str = ""
    strict_match: bool = True


@dataclass(slots=True)
class Candidate:
    result: TorrentResult
    release: Release

    @property
    def keys(self) -> list[str]:
        return self.release.keys

    @property
    def score(self) -> tuple[int, int, int, int]:
        r = self.release
        return (r.resolution_score, r.source_score, r.proper, self.result.seeders or 0)


def _season_key(episode_key: str) -> str:
    return episode_key.rsplit(":", 1)[0].replace("ep:", "season:", 1)


class _KeySet:
    """Identity keys in which a key without a year matches any year of the same title.

    'Dune.1080p' and 'Dune.2021.1080p' may be the same movie, so owning either one
    covers the other; 'Dune.1984' and 'Dune.2021' are certainly different.
    """

    def __init__(self) -> None:
        self._years: dict[str, set[str | None]] = defaultdict(set)

    def add(self, key: str) -> None:
        base, year = split_year(key)
        self._years[base].add(year)

    def __contains__(self, key: str) -> bool:
        base, year = split_year(key)
        years = self._years.get(base)
        return bool(years) and (year is None or None in years or year in years)


class Owned:
    """What is already in the library, plus what this run has picked so far."""

    def __init__(self, keys: set[str] = frozenset(), hashes: set[str] = frozenset(), guids: set[str] = frozenset()):
        self.keys = _KeySet()
        self.hashes = set(hashes)
        self.guids = set(guids)
        self._seasons_with_episodes = _KeySet()
        self._add_keys(keys)

    def _add_keys(self, keys: Iterable[str]) -> None:
        for key in keys:
            self.keys.add(key)
            if key.startswith("ep:"):
                self._seasons_with_episodes.add(_season_key(key))

    def has_result(self, result: TorrentResult) -> bool:
        return bool(
            (result.infohash and result.infohash in self.hashes) or (result.guid and result.guid in self.guids)
        )

    def conflicts(self, keys: list[str]) -> bool:
        for key in keys:
            if key in self.keys:
                return True
            if key.startswith("ep:"):
                if _season_key(key) in self.keys:
                    return True
            elif key.startswith("season:") and key in self._seasons_with_episodes:
                return True
        return False

    def add(self, candidate: Candidate) -> None:
        self._add_keys(candidate.keys)
        if candidate.result.infohash:
            self.hashes.add(candidate.result.infohash)
        if candidate.result.guid:
            self.guids.add(candidate.result.guid)


@dataclass(slots=True)
class Decision:
    chosen: list[Candidate] = field(default_factory=list)
    matched: int = 0
    log: list[str] = field(default_factory=list)


def _reject_reason(cand: Candidate, spec: QuerySpec, f: Filters, owned: Owned) -> str | None:
    res, rel = cand.result, cand.release
    if owned.has_result(res):
        return "already downloaded"
    if not title_matches(spec, rel, f.strict_match):
        return f"title '{rel.title or '?'}' does not match"
    if not season_episode_matches(spec, rel):
        return "wrong season/episode"
    if f.mode == "new" and f.since is not None:
        if res.published is None:
            return "no publish date (new-only mode)"
        if res.published < f.since:
            return f"published {res.published:%Y-%m-%d} before {f.since:%Y-%m-%d}"
    if rel.blocked_source:
        return f"blocked source ({rel.source})"
    if f.resolution and rel.resolution != f.resolution:
        return f"resolution {rel.resolution or 'unknown'} is not {f.resolution}"
    if f.min_seeders and (res.seeders or 0) < f.min_seeders:
        return f"{res.seeders or 0} seeders < {f.min_seeders}"
    if f.max_size_gb and res.size and res.size > f.max_size_gb * 1024**3:
        return f"size {res.size / 1024**3:.1f} GB > {f.max_size_gb:g} GB"
    for term in term_list(f.must_contain):
        if not term_matches(term, res.title):
            return f"missing required '{term}'"
    for term in term_list(f.must_not_contain):
        if term_matches(term, res.title):
            return f"contains excluded '{term}'"
    if not res.link and not res.magnet:
        return "no download link"
    return None


def choose(results: list[TorrentResult], spec: QuerySpec, f: Filters, owned: Owned) -> Decision:
    decision = Decision()
    best_offer: dict[str, Candidate] = {}  # per torrent; several indexers may list the same one
    seen_rows: set[tuple] = set()
    for res in results:
        ident = res.infohash or res.guid or res.title
        row = (ident, res.indexer, res.guid)
        if row in seen_rows:  # the same listing, returned by more than one query
            continue
        seen_rows.add(row)
        cand = Candidate(res, parse_release(res.title))
        reason = _reject_reason(cand, spec, f, owned)
        if reason:
            decision.log.append(f"skip  {res.title}  [{res.indexer}] - {reason}")
        elif ident not in best_offer or cand.score > best_offer[ident].score:
            best_offer[ident] = cand
    passing = list(best_offer.values())
    decision.matched = len(passing)

    # When results name several years for one title, a copy without a year could be any
    # of them. It goes last, so it cannot take the place of the ones that do say.
    years: dict[str, set[str]] = defaultdict(set)
    for cand in passing:
        for base, year in map(split_year, cand.keys):
            if year:
                years[base].add(year)

    def ambiguous(cand: Candidate) -> bool:
        return any(year is None and len(years.get(base, ())) > 1 for base, year in map(split_year, cand.keys))

    by_score = sorted(passing, key=lambda c: c.score, reverse=True)
    by_score.sort(key=ambiguous)
    packs = [c for c in by_score if c.release.kind == "season"]
    episodes = [c for c in by_score if c.release.kind == "episode"]
    rest = [c for c in by_score if c.release.kind not in {"season", "episode"}]

    def best_episode_resolution(pack: Candidate) -> int:
        seasons = set(pack.release.seasons)
        year = pack.release.show_year
        return max(
            (
                c.release.resolution_score
                for c in episodes
                if c.release.title == pack.release.title
                and seasons & set(c.release.seasons)
                and (not year or c.release.show_year in (None, year))
            ),
            default=-1,
        )

    def take(cand: Candidate) -> None:
        decision.chosen.append(cand)
        owned.add(cand)
        decision.log.append(f"GRAB  {cand.result.title}  [{cand.result.indexer}] - {cand.release.quality_label}")

    # Season packs first, so a whole missing season comes as one torrent, unless
    # single episodes are available in a better resolution.
    for pack in packs:
        if owned.conflicts(pack.keys):
            decision.log.append(f"skip  {pack.result.title} - season already (partly) downloaded")
        elif pack.release.resolution_score < best_episode_resolution(pack):
            decision.log.append(f"skip  {pack.result.title} - single episodes available in better quality")
        else:
            take(pack)

    for cand in episodes + rest:
        if owned.conflicts(cand.keys):
            decision.log.append(f"skip  {cand.result.title} - a better or earlier copy is chosen/owned")
        else:
            take(cand)

    decision.chosen.sort(key=_grab_order)
    return decision


def _grab_order(c: Candidate) -> tuple:
    r = c.release
    return (r.title, min(r.seasons, default=0), min(r.episodes, default=0), str(r.air_date or ""), r.name)


def group_counts(decision: Decision) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for c in decision.chosen:
        counts[c.release.kind] += 1
    return dict(counts)
