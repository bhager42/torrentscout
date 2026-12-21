import asyncio
import random
from datetime import timedelta

from tests.test_runner import new_search
from torrent_scout.db import utcnow
from torrent_scout.runner import Runner
from torrent_scout.scheduler import Scheduler


def test_run_now_and_randomized_next_run(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.S01E01.1080p.WEB-DL")
    search_id = new_search(db)

    async def scenario():
        runner = Runner(db, http, tmp_path / "watch", rng=random.Random(1))
        sched = Scheduler(db, runner, rng=random.Random(2))
        sched.start()
        # Unscheduled searches get a first run 5-60 min out, not immediately.
        first = db.get_search(search_id).next_run_at
        assert utcnow() + timedelta(minutes=4) < first < utcnow() + timedelta(minutes=61)
        sched.run_now(search_id)
        for _ in range(100):
            await asyncio.sleep(0.02)
            if db.get_search(search_id).last_run_at:
                break
        await sched.stop()

    asyncio.run(scenario())
    search = db.get_search(search_id)
    assert search.last_status == "1 new"
    hours = (search.next_run_at - utcnow()).total_seconds() / 3600
    assert 19.5 < hours < 28.5  # 24 h +/- 4 h jitter (+ up to 10 min)


def test_next_run_spread(db, http, tmp_path):
    runner = Runner(db, http, tmp_path, rng=random.Random(7))
    now = utcnow()
    times = {round((runner.next_run_time(now) - now).total_seconds() / 3600, 1) for _ in range(50)}
    assert len(times) > 20 and min(times) >= 20 and max(times) <= 28.2


def test_preview_does_not_wait_for_a_running_search(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.S01E01.1080p.WEB-DL")
    search = db.get_search(new_search(db))

    async def scenario():
        sched = Scheduler(db, Runner(db, http, tmp_path / "watch"))
        async with sched.lock:  # a long run (e.g. 80 grabs with pauses) is in progress
            out = await asyncio.wait_for(sched.preview(search), timeout=2)
        return out

    out = asyncio.run(scenario())
    assert out.error is None and len(out.decision.chosen) == 1
