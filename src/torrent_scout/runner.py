"""Run one saved search end to end: query Jackett, choose, grab, record."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from .db import Database, Search, utcnow
from .grabber import GrabError, fetch, write_to_watch
from .jackett import IndexerError, JackettClient, JackettError, TorrentResult
from .parsing import QuerySpec, parse_query, parse_release, title_matches
from .selector import Candidate, Decision, Filters, Owned, choose

log = logging.getLogger(__name__)

MAX_LOG_LINES = 1500
MAX_FALLBACK_ROUNDS = 2  # how often to try the next best copy after failed downloads
MAX_SEASON = 40  # ignore absurd "season" numbers when expanding per-season searches


def seasons_to_search(
    search: Search, spec: QuerySpec, results: list[TorrentResult], owned: Owned
) -> list[int]:
    """Seasons to query one by one, so long shows get past an indexer's page limit.

    Only for "Everything" searches whose query does not already name a season.
    Takes every season seen in matching results, fills the gaps from season 1,
    and leaves out seasons already owned as a full-season pack.
    """
    if not search.season_search or search.mode != "all" or spec.seasons:
        return []
    seen: set[int] = set()
    # The shows found. "Doctor Who 2005" finds releases titled "doctor who" (2005), and
    # "Battlestar Galactica" finds two shows; a season is done when each has its pack.
    shows: dict[str, set[int | None]] = {}
    for result in results:
        rel = parse_release(result.title)
        if rel.kind in ("episode", "season") and title_matches(spec, rel, search.strict_match):
            seen.update(s for s in rel.seasons if 0 < s <= MAX_SEASON)
            if spec.title in (rel.title, f"{rel.title} {rel.year}"):
                shows.setdefault(rel.title, set()).add(rel.show_year)
    if not seen:
        return []
    names = [
        f"{title}@{year}" if year else title
        for title, years in (shows or {spec.title: {None}}).items()
        for year in (years - {None} or {None})
    ]
    return [s for s in range(1, max(seen) + 1) if not all(f"season:{name}:{s}" in owned.keys for name in names)]


@dataclass(slots=True)
class Outcome:
    results: int = 0
    matched: int = 0
    grabbed: int = 0
    error: str | None = None
    decision: Decision | None = None
    lines: list[str] = field(default_factory=list)
    run_id: int | None = None
    skipped_seasons: list[int] = field(default_factory=list)  # preview only: not searched
    searched: bool = False  # at least one indexer answered
    indexer_errors: list[str] = field(default_factory=list)
    failed: int = 0  # releases that could not be downloaded, fallback copies included

    def note_indexer_error(self, message: str) -> None:
        self.lines.append(f"indexer error  {message}")
        if message not in self.indexer_errors:
            self.indexer_errors.append(message)

    @property
    def failed_text(self) -> str:
        return f"{self.failed} download{'s' if self.failed != 1 else ''} failed"

    @property
    def warning(self) -> str | None:
        """Problems that did not stop the run."""
        parts = [self.failed_text] if self.failed else []
        if self.indexer_errors:
            parts.append(f"indexer problems: {summarize(self.indexer_errors)}")
        return "; ".join(parts) or None


def summarize(messages: list[str], limit: int = 3) -> str:
    more = f" (+{len(messages) - limit} more, see the run log)" if len(messages) > limit else ""
    return "; ".join(messages[:limit]) + more


def _offer(result: TorrentResult) -> tuple[str, str | None]:
    """One indexer's offer of a torrent, recognizable when several queries return it."""
    return (result.indexer, result.guid or result.link or result.magnet)


def filters_for(search: Search, resolution: str | None) -> Filters:
    return Filters(
        mode=search.mode,
        since=search.since,
        resolution=resolution,
        min_seeders=search.min_seeders,
        max_size_gb=search.max_size_gb,
        must_contain=search.must_contain,
        must_not_contain=search.must_not_contain,
        strict_match=search.strict_match,
    )


class Runner:
    def __init__(
        self,
        db: Database,
        http: httpx.AsyncClient,
        watch_dir: Path,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.db = db
        self.http = http
        self.watch_dir = watch_dir
        self.sleep = sleep
        self.rng = rng or random.Random()

    def jackett(self) -> JackettClient:
        return JackettClient(self.db.get_setting("jackett_url"), self.db.get_setting("jackett_api_key"), self.http)

    def next_run_time(self, now: datetime | None = None) -> datetime:
        now = now or utcnow()
        interval = max(self.db.get_float("interval_hours"), 1.0)
        jitter = min(max(self.db.get_float("jitter_hours"), 0.0), interval * 0.9)
        hours = interval + self.rng.uniform(-jitter, jitter)
        return now + timedelta(hours=max(hours, 0.5), seconds=self.rng.randint(0, 600))

    async def _pause(self, low_key: str, high_key: str) -> None:
        low = max(self.db.get_float(low_key), 0.0)
        high = max(self.db.get_float(high_key), low)
        if high > 0:
            await self.sleep(self.rng.uniform(low, high))

    async def _query(
        self, client: JackettClient, search: Search, text: str, out: Outcome, failed: set[str],
        *, pause_first: bool = False,
    ) -> list[TorrentResult]:
        """Search each indexer. One that fails is noted, added to ``failed`` and not asked again in this run."""
        results: list[TorrentResult] = []
        pause = pause_first
        for indexer in search.indexers or ["all"]:
            if indexer in failed:
                continue
            if pause:
                await self._pause("indexer_delay_min_seconds", "indexer_delay_max_seconds")
            pause = True
            try:
                resp = await client.search(text, indexer, search.categories)
            except IndexerError as exc:
                failed.add(indexer)
                out.note_indexer_error(f"{indexer}: {exc}")
                continue
            out.lines.append(f"search '{text}' on {indexer}: {len(resp.results)} results")
            for error in resp.errors:
                out.note_indexer_error(error)
            if resp.errors and not resp.indexers_ok:
                failed.add(indexer)
            else:
                out.searched = True
            results += resp.results
        return results

    async def _collect(
        self, search: Search, spec: QuerySpec, out: Outcome, *, expand_seasons: bool = True
    ) -> list[TorrentResult]:
        client = self.jackett()
        failed: set[str] = set()
        results = await self._query(client, search, spec.search_text, out, failed)
        # Parsing hundreds of names takes seconds; a worker thread keeps the web UI responsive.
        seasons = await asyncio.to_thread(
            seasons_to_search, search, spec, results, Owned(*self.db.owned_sets())
        )
        if seasons and expand_seasons:
            for season in seasons:
                results += await self._query(
                    client, search, spec.season_text(season), out, failed, pause_first=True
                )
        elif seasons:
            out.skipped_seasons = seasons
            labels = ", ".join(f"S{s:02d}" for s in seasons)
            out.lines.append(f"per-season search: a real run also searches {labels} (skipped in preview)")
        out.results = len(results)
        if out.indexer_errors and not out.searched:
            out.error = f"No indexer could be searched: {summarize(out.indexer_errors)}"
        return results

    async def _choose(self, search: Search, spec: QuerySpec, results: list[TorrentResult], out: Outcome) -> Decision:
        owned = Owned(*self.db.owned_sets())
        decision = await asyncio.to_thread(choose, results, spec, filters_for(search, spec.resolution), owned)
        out.matched = decision.matched
        out.decision = decision
        out.lines += decision.log
        return decision

    async def preview(self, search: Search) -> Outcome:
        out = Outcome()
        spec = parse_query(search.query, search.resolution)
        try:
            results = await self._collect(search, spec, out, expand_seasons=False)
            await self._choose(search, spec, results, out)
        except JackettError as exc:
            out.error = str(exc)
        return out

    async def _grab_all(
        self, search: Search, spec: QuerySpec, results: list[TorrentResult], pending: list[Candidate], out: Outcome
    ) -> None:
        """Download the chosen releases; when one fails, fall back to the next best copy.

        Fallback rounds are limited so a site that refuses every download is not hammered.
        """
        failed: list[Candidate] = []
        duplicates: list[Candidate] = []  # content already owned under another name
        pause = False
        for attempt in range(1 + MAX_FALLBACK_ROUNDS):
            failed_before = len(failed)
            for cand in pending:
                if cand.result.guid and self.db.is_known_duplicate(cand.result.indexer, cand.result.guid):
                    out.lines.append(f"skip  {cand.result.title} - same torrent already downloaded")
                    duplicates.append(cand)
                    continue
                if pause:
                    await self._pause("grab_delay_min_seconds", "grab_delay_max_seconds")
                pause = True
                if not await self._grab(search, cand, failed, duplicates, out):
                    return
            if len(failed) == failed_before or attempt == MAX_FALLBACK_ROUNDS:
                break
            dead = {_offer(c.result) for c in failed}
            alive = [r for r in results if _offer(r) not in dead]
            owned = self._owned_with(duplicates)
            decision = await asyncio.to_thread(choose, alive, spec, filters_for(search, spec.resolution), owned)
            pending = decision.chosen
            if not pending:
                break
            out.lines.append("trying the next best copy of failed downloads")
            out.lines += [line for line in decision.log if line.startswith("GRAB")]

        owned = self._owned_with(duplicates)
        out.failed = len({tuple(c.keys) for c in failed if not owned.conflicts(c.keys)})

    def _owned_with(self, extra: list[Candidate]) -> Owned:
        owned = Owned(*self.db.owned_sets())
        for cand in extra:
            owned.add(cand)
        return owned

    async def _grab(
        self, search: Search, cand: Candidate, failed: list[Candidate], duplicates: list[Candidate], out: Outcome
    ) -> bool:
        """Fetch, write and record one release. False means the run must stop."""
        title = cand.result.title
        if self._deleted(search, out):
            return False
        try:
            payload = await fetch(self.http, cand.result)
        except GrabError as exc:
            out.lines.append(f"FAIL  {title} - {exc}")
            failed.append(cand)
            return True
        # Checked again after the download: a file must never be written that cannot be
        # recorded. There is no await from here on, so nothing can change in between.
        if self._deleted(search, out):
            return False
        if payload.infohash and self.db.has_infohash(payload.infohash):
            if cand.result.guid:
                self.db.remember_hash(cand.result.indexer, cand.result.guid, payload.infohash)
            out.lines.append(f"skip  {title} - same torrent already downloaded")
            duplicates.append(cand)
            return True
        try:
            file_name = write_to_watch(self.watch_dir, title, payload)
        except OSError as exc:
            out.error = f"Cannot write to watch folder {self.watch_dir}: {exc.strerror or exc}"
            out.lines.append(f"FAIL  {title} - {out.error}")
            return False
        self.db.add_torrent(
            {
                "search_id": search.id,
                "title": title,
                "indexer": cand.result.indexer,
                "infohash": payload.infohash,
                "guid": cand.result.guid,
                "details_url": cand.result.details_url,
                "size": cand.result.size,
                "seeders": cand.result.seeders,
                "published_at": cand.result.published.isoformat() if cand.result.published else None,
                "quality": cand.release.quality_label,
                "file_name": file_name,
                "kind": payload.kind,
                "grabbed_at": utcnow().isoformat(),
            },
            cand.keys,
        )
        out.grabbed += 1
        out.lines.append(f"sent  {file_name}")
        return True

    def _deleted(self, search: Search, out: Outcome) -> bool:
        if self.db.get_search(search.id) is not None:
            return False
        out.error = "The search was deleted while it was running."
        return True

    async def run(self, search_id: int, trigger: str) -> Outcome:
        out = Outcome()
        search = self.db.get_search(search_id)
        if search is None:
            out.error = "search was deleted"
            return out
        run_id = self.db.start_run(search_id, trigger)
        out.run_id = run_id
        started = utcnow()
        spec = parse_query(search.query, search.resolution)
        try:
            results = await self._collect(search, spec, out)
            decision = await self._choose(search, spec, results, out)
            await self._grab_all(search, spec, results, decision.chosen, out)
        except JackettError as exc:
            out.error = str(exc)
        except Exception as exc:  # keep the scheduler alive; record what happened
            log.exception("run of search %s failed", search_id)
            out.error = f"Unexpected error: {type(exc).__name__}: {exc}"

        status = f"{out.grabbed} new" if out.grabbed else "Nothing new"
        if out.failed and not out.grabbed and not out.error:
            out.error = f"{out.failed_text} (see the run log)"
        if out.error:
            out.lines.append(f"ERROR {out.error}")
            status = f"Error: {out.error}"
        elif out.warning:
            status = f"Warning: {status}; {out.warning}"
        lines = out.lines
        if len(lines) > MAX_LOG_LINES:
            lines = lines[:MAX_LOG_LINES] + [f"... {len(out.lines) - MAX_LOG_LINES} more lines"]
        self.db.finish_run(
            run_id, results=out.results, matched=out.matched, grabbed=out.grabbed, error=out.error,
            warning=out.warning, log="\n".join(lines),
        )
        if self.db.get_search(search_id):
            self.db.mark_run(search_id, status, started, self.next_run_time())
        return out
