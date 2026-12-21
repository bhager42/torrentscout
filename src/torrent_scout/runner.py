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
from .jackett import JackettClient, JackettError, TorrentResult
from .parsing import QuerySpec, parse_query, parse_release, title_matches
from .selector import Decision, Filters, Owned, choose

log = logging.getLogger(__name__)

MAX_LOG_LINES = 1500
MAX_SEASON = 40  # ignore absurd "season" numbers when expanding per-season searches


def seasons_to_search(
    search: Search, spec: QuerySpec, results: list[TorrentResult], owned_keys: set[str]
) -> list[int]:
    """Seasons to query one by one, so long shows get past an indexer's page limit.

    Only for "Everything" searches whose query does not already name a season.
    Takes every season seen in matching results, fills the gaps from season 1,
    and leaves out seasons already owned as a full-season pack.
    """
    if not search.season_search or search.mode != "all" or spec.seasons:
        return []
    seen: set[int] = set()
    for result in results:
        rel = parse_release(result.title)
        if rel.kind in ("episode", "season") and title_matches(spec, rel, search.strict_match):
            seen.update(s for s in rel.seasons if 0 < s <= MAX_SEASON)
    if not seen:
        return []
    return [s for s in range(1, max(seen) + 1) if f"season:{spec.title}:{s}" not in owned_keys]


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
        self, client: JackettClient, search: Search, text: str, out: Outcome, *, pause_first: bool = False
    ) -> list[TorrentResult]:
        results: list[TorrentResult] = []
        for n, indexer in enumerate(search.indexers or ["all"]):
            if n or pause_first:
                await self._pause("indexer_delay_min_seconds", "indexer_delay_max_seconds")
            resp = await client.search(text, indexer, search.categories)
            out.lines.append(f"search '{text}' on {indexer}: {len(resp.results)} results")
            out.lines += [f"indexer error  {e}" for e in resp.errors]
            results += resp.results
        return results

    async def evaluate(self, search: Search, out: Outcome, *, expand_seasons: bool = True) -> Decision:
        spec = parse_query(search.query, search.resolution)
        client = self.jackett()
        results = await self._query(client, search, spec.search_text, out)
        keys, hashes, guids = self.db.owned_sets()
        seasons = seasons_to_search(search, spec, results, keys)
        if seasons and expand_seasons:
            for season in seasons:
                results += await self._query(client, search, spec.season_text(season), out, pause_first=True)
        elif seasons:
            out.skipped_seasons = seasons
            labels = ", ".join(f"S{s:02d}" for s in seasons)
            out.lines.append(f"per-season search: a real run also searches {labels} (skipped in preview)")
        out.results = len(results)
        decision = choose(results, spec, filters_for(search, spec.resolution), Owned(keys, hashes, guids))
        out.matched = decision.matched
        out.decision = decision
        return decision

    async def preview(self, search: Search) -> Outcome:
        out = Outcome()
        try:
            decision = await self.evaluate(search, out, expand_seasons=False)
            out.lines += decision.log
        except JackettError as exc:
            out.error = str(exc)
        return out

    async def run(self, search_id: int, trigger: str) -> Outcome:
        out = Outcome()
        search = self.db.get_search(search_id)
        if search is None:
            out.error = "search was deleted"
            return out
        run_id = self.db.start_run(search_id, trigger)
        out.run_id = run_id
        started = utcnow()
        try:
            decision = await self.evaluate(search, out)
            out.lines += decision.log
            for n, cand in enumerate(decision.chosen):
                if n:
                    await self._pause("grab_delay_min_seconds", "grab_delay_max_seconds")
                try:
                    payload = await fetch(self.http, cand.result)
                except GrabError as exc:
                    out.lines.append(f"FAIL  {cand.result.title} - {exc}")
                    continue
                if payload.infohash and self.db.one(
                    "SELECT 1 FROM torrents WHERE infohash = ?", (payload.infohash,)
                ):
                    out.lines.append(f"skip  {cand.result.title} - same torrent already downloaded")
                    continue
                try:
                    file_name = write_to_watch(self.watch_dir, cand.result.title, payload)
                except OSError as exc:
                    out.error = f"Cannot write to watch folder {self.watch_dir}: {exc.strerror or exc}"
                    out.lines.append(f"FAIL  {cand.result.title} - {out.error}")
                    break
                self.db.add_torrent(
                    {
                        "search_id": search.id,
                        "title": cand.result.title,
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
        except JackettError as exc:
            out.error = str(exc)
        except Exception as exc:  # keep the scheduler alive; record what happened
            log.exception("run of search %s failed", search_id)
            out.error = f"Unexpected error: {type(exc).__name__}: {exc}"

        if out.error:
            out.lines.append(f"ERROR {out.error}")
            status = f"Error: {out.error}"
        else:
            status = f"{out.grabbed} new" if out.grabbed else "Nothing new"
        lines = out.lines
        if len(lines) > MAX_LOG_LINES:
            lines = lines[:MAX_LOG_LINES] + [f"... {len(out.lines) - MAX_LOG_LINES} more lines"]
        self.db.finish_run(
            run_id, results=out.results, matched=out.matched, grabbed=out.grabbed, error=out.error,
            log="\n".join(lines),
        )
        if self.db.get_search(search_id):
            self.db.mark_run(search_id, status, started, self.next_run_time())
        return out
