"""Background scheduler.

* Only one search runs (searches and downloads) at a time.
* Each search runs about once per interval at a randomized time.
* After any run there is a random quiet gap before the next *scheduled* run,
  so a backlog (e.g. after the NAS was off) is worked off slowly.
* "Run now" jumps the queue but still waits for a run in progress.
* Preview never waits for a run: it only searches (one request per indexer)
  and never downloads. Previews run one at a time among themselves.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from datetime import datetime, timedelta

from .db import Database, Search, utcnow
from .runner import Outcome, Runner

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, db: Database, runner: Runner, rng: random.Random | None = None) -> None:
        self.db = db
        self.runner = runner
        self.rng = rng or random.Random()
        self.lock = asyncio.Lock()
        self.preview_lock = asyncio.Lock()
        self.running: int | None = None
        self.queued: list[int] = []
        self.quiet_until: datetime = utcnow()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    def first_run_time(self) -> datetime:
        return utcnow() + timedelta(minutes=self.rng.uniform(5, 60))

    def start(self) -> None:
        self.db.close_orphan_runs()
        for search in self.db.searches_without_schedule():
            self.db.set_next_run(search.id, self.first_run_time())
        # Don't fire immediately on container start.
        self.quiet_until = utcnow() + timedelta(seconds=self.rng.uniform(60, 300))
        self._task = asyncio.create_task(self._loop(), name="scheduler")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def run_now(self, search_id: int) -> None:
        if search_id not in self.queued and search_id != self.running:
            self.queued.append(search_id)
        self._wake.set()

    def is_busy(self, search_id: int) -> str | None:
        if search_id == self.running:
            return "running"
        if search_id in self.queued:
            return "queued"
        return None

    async def preview(self, search: Search) -> Outcome:
        async with self.preview_lock:
            return await self.runner.preview(search)

    def _gap(self) -> timedelta:
        low = max(self.db.get_float("gap_min_minutes"), 0.0)
        high = max(self.db.get_float("gap_max_minutes"), low)
        return timedelta(minutes=self.rng.uniform(low, high))

    async def _run(self, search_id: int, trigger: str) -> None:
        async with self.lock:
            self.running = search_id
            try:
                outcome = await self.runner.run(search_id, trigger)
                log.info(
                    "search %s (%s): %s results, %s matched, %s grabbed%s",
                    search_id, trigger, outcome.results, outcome.matched, outcome.grabbed,
                    f", error: {outcome.error}" if outcome.error else "",
                )
            finally:
                self.running = None
                self.quiet_until = utcnow() + self._gap()

    async def _loop(self) -> None:
        while True:
            try:
                if self.queued:
                    await self._run(self.queued.pop(0), "manual")
                    continue
                if utcnow() >= self.quiet_until and (due := self.db.next_due(utcnow())):
                    await self._run(due.id, "schedule")
                    continue
                self._wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=20)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scheduler loop error")
                await asyncio.sleep(30)
