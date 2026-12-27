import asyncio
import json
from datetime import UTC, datetime

import httpx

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
        assert database.one("PRAGMA user_version")[0] == 5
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


def test_deleting_a_search_mid_run_writes_nothing_unrecorded(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.S01E01.1080p.WEB-DL")
    fake_jackett.add("Show.S01E02.1080p.WEB-DL")
    db.set_setting("grab_delay_max_seconds", "1")
    search_id = new_search(db)

    async def delete_during_pause(_seconds):
        db.delete_search(search_id)

    watch = tmp_path / "watch"
    out = run(Runner(db, http, watch, sleep=delete_during_pause).run(search_id, "manual"))
    assert "deleted" in out.error
    assert len(list(watch.iterdir())) == db.list_torrents()[1] == 1
    assert len(fake_jackett.downloads) == 1


def test_deleting_a_search_during_a_download_writes_nothing(db, fake_jackett, tmp_path):
    fake_jackett.add("Show.S01E01.1080p.WEB-DL")
    search_id = new_search(db)

    def handler(request):
        if "/dl/" in request.url.path:
            db.delete_search(search_id)
        return fake_jackett.handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = run(Runner(db, client, tmp_path / "watch").run(search_id, "manual"))
    assert "deleted" in out.error and out.grabbed == 0
    assert not (tmp_path / "watch").exists() and db.list_torrents()[1] == 0


DEAD = "http://jackett:9117/dead"


def test_failed_download_falls_back_to_next_best_copy(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.S01E01.1080p.BluRay-DEAD", Link=DEAD)
    fake_jackett.add("Show.S01E01.1080p.WEB-DL-GOOD")
    fake_jackett.add("Show.S01E01.1080p.HDTV-WORSE")
    fake_jackett.add("Show.S01E02.1080p.WEB-DL-GOOD")
    search_id = new_search(db)
    out = run(Runner(db, http, tmp_path / "watch").run(search_id, "manual"))
    assert out.error is None and out.warning is None and out.failed == 0
    assert {t["title"] for t in db.list_torrents()[0]} == {
        "Show.S01E01.1080p.WEB-DL-GOOD", "Show.S01E02.1080p.WEB-DL-GOOD",
    }
    assert db.get_search(search_id).last_status == "2 new"


def test_all_downloads_failing_is_an_error_with_limited_attempts(db, fake_jackett, tmp_path):
    for n in range(6):
        fake_jackett.add(f"Show.S01E01.1080p.WEB-DL-G{n}", Link=f"{DEAD}/{n}")
    attempts = []

    def handler(request):
        if "/dead/" in request.url.path:
            attempts.append(request.url.path)
        return fake_jackett.handler(request)

    search_id = new_search(db)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = run(Runner(db, client, tmp_path / "watch").run(search_id, "manual"))
    assert out.grabbed == 0 and "1 download failed" in out.error
    assert len(attempts) == len(set(attempts)) == 3
    assert db.get_search(search_id).last_status.startswith("Error")


def test_some_downloads_failing_is_a_warning(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.S01E01.1080p.WEB-DL", Link=DEAD)
    fake_jackett.add("Show.S01E02.1080p.WEB-DL")
    search_id = new_search(db)
    out = run(Runner(db, http, tmp_path / "watch").run(search_id, "manual"))
    assert out.error is None and out.grabbed == 1
    assert db.get_search(search_id).last_status == "Warning: 1 new; 1 download failed"
    assert db.list_runs(search_id)[0]["warning"] == "1 download failed"


def test_one_failing_indexer_keeps_the_others_results(db, fake_jackett, tmp_path):
    _season_results(fake_jackett)
    bad = []

    def handler(request):
        if "/bad/" in request.url.path:
            bad.append(request.url.path)
            raise httpx.ReadTimeout("slow")
        return fake_jackett.handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    search_id = new_search(db, indexers=["bad", "testtracker"], season_search=True)
    out = run(Runner(db, client, tmp_path / "watch").run(search_id, "manual"))
    assert out.error is None and out.grabbed == 2
    assert "bad: Jackett did not answer" in out.warning
    assert len(bad) == 1  # not asked again for every season


def test_indexer_errors_are_visible(db, tmp_path):
    reply = {"Results": [], "Indexers": [{"Name": "1337x", "Error": "Challenge detected"}]}
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=reply)))
    runner = Runner(db, client, tmp_path / "watch")
    search_id = new_search(db)
    assert "1337x: Challenge detected" in run(runner.run(search_id, "manual")).error
    assert db.get_search(search_id).last_status.startswith("Error")

    reply["Indexers"].append({"Name": "Other", "Error": None})  # one indexer works: only a warning
    out = run(runner.run(search_id, "manual"))
    assert out.error is None and "1337x" in out.warning
    assert db.get_search(search_id).last_status.startswith("Warning: Nothing new")


def test_long_non_latin_title_is_written(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.S01E01.1080p.WEB-DL " + "Русский перевод " * 10)
    fake_jackett.add("Show.S01E02.1080p.WEB-DL")
    out = run(Runner(db, http, tmp_path / "watch").run(new_search(db), "manual"))
    assert out.error is None and out.grabbed == 2


def test_known_duplicate_is_not_downloaded_again(db, http, fake_jackett, tmp_path):
    # Two listings of one torrent; the info hash is only known after following the link.
    titles = ["Show.S01E01.1080p.WEB", "Show.S01E02.1080p.WEB"]
    fake_jackett.magnet_redirect.update(titles)
    for title in titles:
        fake_jackett.add(title)
    runner, search_id = Runner(db, http, tmp_path / "watch"), new_search(db)
    assert run(runner.run(search_id, "manual")).grabbed == 1
    assert sorted(fake_jackett.downloads) == titles
    out = run(runner.run(search_id, "manual"))
    assert out.grabbed == 0 and len(fake_jackett.downloads) == 2
    assert any("same torrent already downloaded" in line for line in out.lines)

    db.forget_torrent(db.list_torrents()[0][0]["id"])  # forgetting must still allow a re-download
    assert run(runner.run(search_id, "manual")).grabbed == 1


def test_season_search_skips_owned_pack_when_query_has_a_year(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.2005.S02E01.1080p.WEB-DL")
    pack = {"title": "x", "infohash": "c" * 40, "kind": "torrent", "grabbed_at": utcnow().isoformat()}
    db.add_torrent(pack, ["season:show:1"])
    search_id = new_search(db, query="Show 2005 1080p", season_search=True)
    run(Runner(db, http, tmp_path / "watch").run(search_id, "manual"))
    assert _queries(fake_jackett) == ["Show 2005 1080p", "Show 2005 S02 1080p"]


def test_parsing_runs_outside_the_event_loop_thread(db, http, fake_jackett, tmp_path, monkeypatch):
    """guessit is slow; on the event loop it would freeze the web UI."""
    import threading

    from torrent_scout import parsing

    threads = set()

    def guess(name):
        threads.add(threading.current_thread())
        return {}

    monkeypatch.setattr(parsing, "_guess", guess)
    fake_jackett.add("Show.S01E01.1080p.WEB-DL")
    runner, search_id = Runner(db, http, tmp_path / "watch"), new_search(db, season_search=True)
    run(runner.preview(db.get_search(search_id)))
    run(runner.run(search_id, "manual"))
    assert threads and threading.main_thread() not in threads


def test_season_search_with_two_shows_of_one_name(db, http, fake_jackett, tmp_path):
    fake_jackett.add("Show.1978.S01E01.1080p.WEB-DL")
    fake_jackett.add("Show.2003.S02E01.1080p.WEB-DL")
    for n, keys in enumerate((["season:show@1978:1"], ["season:show@1978:2", "season:show@2003:2"])):
        db.add_torrent(
            {"title": "x", "infohash": str(n) * 40, "kind": "torrent", "grabbed_at": utcnow().isoformat()}, keys
        )
    run(Runner(db, http, tmp_path / "watch").run(new_search(db, season_search=True), "manual"))
    assert _queries(fake_jackett) == ["Show 1080p", "Show S01 1080p"]  # the 2003 season 1 is still missing


def test_history_keys_are_converted(tmp_path):
    path = tmp_path / "old.db"
    database = Database(path)
    old = {
        "Дюна.2021.1080p.WEB-DL": (["other:2021 web dl"], {"movie:дюна:2021"}),
        "Show.2003.S01E01.1080p": (["ep:show:1:1"], {"ep:show@2003:1:1"}),
        "Dune.2021.1080p": (["movie:dune:2021"], {"movie:dune:2021"}),
        "Some.Album.2020.FLAC": (["other:custom"], None),
        "Plain.S01E01.1080p": (["ep:untouched:1:1"], {"ep:untouched:1:1"}),
    }
    for n, (title, (keys, _)) in enumerate(old.items()):
        database.add_torrent(
            {"title": title, "infohash": str(n) * 40, "kind": "torrent", "grabbed_at": utcnow().isoformat()}, keys
        )
    database.execute("PRAGMA user_version=4")
    database.close()

    for _ in range(2):  # opening it again changes nothing
        database = Database(path)
        for row in database.list_torrents()[0]:
            stored = {k["key"] for k in database.query("SELECT key FROM torrent_keys WHERE torrent_id = ?", (row["id"],))}
            assert set(json.loads(row["keys"])) == stored
            expected = old[row["title"]][1]
            assert stored == expected if expected else "other:custom" in stored
        database.close()
