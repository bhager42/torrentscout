import asyncio
from datetime import UTC, datetime

from torrent_scout.db import Database, utcnow
from torrent_scout.runner import Runner


def new_search(db, **overrides):
    values = {
        "name": "Show", "query": "Show 1080p", "mode": "all", "since": utcnow(), "indexers": [],
        "categories": [], "resolution": None, "min_seeders": 1, "max_size_gb": None, "must_contain": "",
        "must_not_contain": "", "strict_match": True, "enabled": True,
    }
    values.update(overrides)
    return db.create_search(values, None)


def run(coro):
    return asyncio.run(coro)


def test_full_run_writes_watch_files_and_never_repeats(db, http, fake_jackett, tmp_path):
    watch = tmp_path / "watch"
    fake_jackett.add("Show.S01E01.1080p.WEB-DL-GRP")
    fake_jackett.add("Show.S01E01.1080p.WEBRip-LOW")
    fake_jackett.add("Show.S01E02.1080p.WEB-DL-GRP")
    fake_jackett.add("Show.S01E02.2160p.WEB-DL-GRP")  # wrong resolution for this search
    fake_jackett.magnet_redirect.add("Show.S01E02.1080p.WEB-DL-GRP")
    search_id = new_search(db)
    runner = Runner(db, http, watch)

    out = run(runner.run(search_id, "manual"))
    assert out.error is None, out.lines
    assert out.grabbed == 2
    files = sorted(p.name for p in watch.iterdir())
    assert len(files) == 2
    assert any(f.endswith(".torrent") and "S01E01.1080p.WEB-DL" in f for f in files)
    assert any(f.endswith(".magnet") for f in files)
    assert fake_jackett.searches[0]["Query"] == ["Show 1080p"]  # quality kept in the Jackett query

    # A new release group posts S01E01 again, plus a genuinely new episode.
    fake_jackett.add("Show.S01E01.1080p.WEB-DL-OTHER")
    fake_jackett.add("Show.S01E03.1080p.WEB-DL-GRP")
    out = run(runner.run(search_id, "schedule"))
    assert out.grabbed == 1
    assert len(list(watch.iterdir())) == 3

    rows, total = db.list_torrents()
    assert total == 3
    search = db.get_search(search_id)
    assert search.last_status == "1 new"
    assert search.next_run_at > utcnow()
    runs = db.list_runs(search_id)
    assert [r["grabbed"] for r in runs] == [1, 2]


def test_forget_allows_redownload(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.S01E01.1080p.WEB-DL-GRP")
    search_id = new_search(db)
    runner = Runner(db, http, tmp_path / "watch")
    assert run(runner.run(search_id, "manual")).grabbed == 1
    assert run(runner.run(search_id, "manual")).grabbed == 0
    rows, _ = db.list_torrents()
    db.forget_torrent(rows[0]["id"])
    assert run(runner.run(search_id, "manual")).grabbed == 1


def test_new_mode_and_specific_indexers(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.S02E01.1080p.WEB-DL", PublishDate="2026-11-01T00:00:00Z")
    fake_jackett.add("Show.S02E02.1080p.WEB-DL", PublishDate="2026-12-10T00:00:00Z")
    search_id = new_search(
        db, mode="new", since=datetime(2026, 12, 1, tzinfo=UTC), indexers=["testtracker", "other"], categories=[5000]
    )
    out = run(Runner(db, http, tmp_path / "watch").run(search_id, "manual"))
    assert out.grabbed == 1
    assert [s["path"] for s in fake_jackett.searches] == [
        "/api/v2.0/indexers/testtracker/results", "/api/v2.0/indexers/other/results",
    ]
    assert fake_jackett.searches[0]["Category[]"] == ["5000"]


def test_jackett_error_is_recorded(db, http, fake_jackett, tmp_path):
    db.set_setting("jackett_api_key", "wrong")
    search_id = new_search(db)
    out = run(Runner(db, http, tmp_path / "watch").run(search_id, "manual"))
    assert out.error and "API key" in out.error
    assert db.get_search(search_id).last_status.startswith("Error")


def test_unwritable_watch_folder(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.S01E01.1080p.WEB-DL-GRP")
    blocker = tmp_path / "file"
    blocker.write_text("not a folder")
    out = run(Runner(db, http, blocker / "watch").run(new_search(db), "manual"))
    assert out.grabbed == 0 and "watch folder" in (out.error or "")
    assert db.list_torrents()[1] == 0  # not recorded, so it is retried next time


def _season_results(fake_jackett):
    fake_jackett.add("Show.S01E01.1080p.WEB-DL-GRP")
    fake_jackett.add("Show.S04E02.1080p.WEB-DL-GRP")
    fake_jackett.add("Other.Show.S09E01.1080p.WEB-DL-GRP")  # different title: must not add seasons


def _queries(fake_jackett):
    return [s["Query"][0] for s in fake_jackett.searches]


def test_season_search_queries_each_missing_season(db, http, fake_jackett, tmp_path):
    _season_results(fake_jackett)
    db.add_torrent(  # season 2 already owned as a full pack: not searched again
        {"title": "Show.S02.1080p.WEB-DL", "infohash": "c" * 40, "kind": "torrent", "grabbed_at": utcnow().isoformat()},
        ["season:show:2"],
    )
    search_id = new_search(db, season_search=True)
    assert db.get_search(search_id).season_search
    out = run(Runner(db, http, tmp_path / "watch").run(search_id, "manual"))
    assert out.error is None, out.lines
    assert _queries(fake_jackett) == ["Show 1080p", "Show S01 1080p", "Show S03 1080p", "Show S04 1080p"]
    assert out.grabbed == 2  # results from every query are de-duplicated before choosing


def test_season_search_preview_lists_seasons_without_querying(db, http, fake_jackett, tmp_path):
    _season_results(fake_jackett)
    search = db.get_search(new_search(db, season_search=True))
    out = run(Runner(db, http, tmp_path / "watch").preview(search))
    assert _queries(fake_jackett) == ["Show 1080p"]
    assert out.skipped_seasons == [1, 2, 3, 4]


def test_season_search_only_when_it_applies(db, http, fake_jackett, tmp_path):
    _season_results(fake_jackett)
    runner = Runner(db, http, tmp_path / "watch")
    for overrides in (
        {"season_search": False},
        {"season_search": True, "mode": "new"},
        {"season_search": True, "query": "Show S04 1080p"},
    ):
        fake_jackett.searches.clear()
        run(runner.run(new_search(db, **overrides), "manual"))
        assert len(fake_jackett.searches) == 1, overrides


def test_old_database_gains_season_search_column(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE searches (id INTEGER PRIMARY KEY, name TEXT NOT NULL, query TEXT NOT NULL, mode TEXT NOT NULL,"
        " since TEXT NOT NULL, indexers TEXT NOT NULL DEFAULT '[]', categories TEXT NOT NULL DEFAULT '[]',"
        " resolution TEXT, min_seeders INTEGER NOT NULL DEFAULT 1, max_size_gb REAL,"
        " must_contain TEXT NOT NULL DEFAULT '', must_not_contain TEXT NOT NULL DEFAULT '',"
        " strict_match INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,"
        " last_run_at TEXT, next_run_at TEXT, last_status TEXT)"
    )
    conn.execute("INSERT INTO searches (name, query, mode, since, created_at) VALUES ('Old', 'Old', 'all', "
                 "'2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')")
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()

    database = Database(path)
    try:
        assert database.list_searches()[0].season_search is False
        assert database.one("PRAGMA user_version")[0] == 2
    finally:
        database.close()


def test_watch_folder_that_refuses_chmod(db, http, fake_jackett, tmp_path, monkeypatch):
    """TrueNAS ACL datasets reject chmod with EPERM; the file must still be delivered."""
    import errno
    import os

    def refuse(*args, **kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "chmod", refuse)
    fake_jackett.add("Show.S01E01.1080p.WEB-DL-GRP")
    watch = tmp_path / "watch"
    out = run(Runner(db, http, watch).run(new_search(db), "manual"))
    assert out.error is None and out.grabbed == 1, out.lines
    assert [p.suffix for p in watch.iterdir()] == [".torrent"]  # no leftover .part file
