"""SQLite storage: settings, saved searches, grabbed torrents and run history."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import config
from .parsing import parse_release, split_year

SCHEMA_VERSION = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS searches (
    id               INTEGER PRIMARY KEY,
    name             TEXT NOT NULL,
    query            TEXT NOT NULL,
    mode             TEXT NOT NULL CHECK (mode IN ('all', 'new')),
    since            TEXT NOT NULL,              -- UTC ISO; 'new' mode ignores older releases
    indexers         TEXT NOT NULL DEFAULT '[]', -- JSON list of Jackett indexer ids; [] = all
    categories       TEXT NOT NULL DEFAULT '[]', -- JSON list of Torznab category ids; [] = any
    resolution       TEXT,                       -- '2160p', '1080p', ... or NULL = best available
    min_seeders      INTEGER NOT NULL DEFAULT 1,
    max_size_gb      REAL,
    must_contain     TEXT NOT NULL DEFAULT '',
    must_not_contain TEXT NOT NULL DEFAULT '',
    strict_match     INTEGER NOT NULL DEFAULT 1,
    season_search    INTEGER NOT NULL DEFAULT 0, -- 'all' mode: also query "<title> Sxx" per season
    enabled          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    last_run_at      TEXT,
    next_run_at      TEXT,
    last_status      TEXT
);

CREATE TABLE IF NOT EXISTS torrents (
    id           INTEGER PRIMARY KEY,
    search_id    INTEGER REFERENCES searches(id) ON DELETE SET NULL,
    title        TEXT NOT NULL,
    indexer      TEXT,
    infohash     TEXT UNIQUE,
    guid         TEXT,
    details_url  TEXT,
    size         INTEGER,
    seeders      INTEGER,
    published_at TEXT,
    quality      TEXT,
    keys         TEXT NOT NULL DEFAULT '[]',
    file_name    TEXT,
    kind         TEXT NOT NULL,                 -- 'torrent' | 'magnet'
    grabbed_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS torrents_search ON torrents(search_id);
CREATE INDEX IF NOT EXISTS torrents_guid ON torrents(guid);
CREATE INDEX IF NOT EXISTS torrents_grabbed ON torrents(grabbed_at);

CREATE TABLE IF NOT EXISTS torrent_keys (
    torrent_id INTEGER NOT NULL REFERENCES torrents(id) ON DELETE CASCADE,
    key        TEXT NOT NULL,
    PRIMARY KEY (torrent_id, key)
);
CREATE INDEX IF NOT EXISTS torrent_keys_key ON torrent_keys(key);

-- Listings whose info hash was only known after downloading and turned out to be
-- a torrent we already had. Remembered so they are not fetched again on every run.
CREATE TABLE IF NOT EXISTS known_hashes (
    indexer  TEXT NOT NULL,
    guid     TEXT NOT NULL,
    infohash TEXT NOT NULL,
    PRIMARY KEY (indexer, guid)
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    search_id   INTEGER REFERENCES searches(id) ON DELETE CASCADE,
    trigger     TEXT NOT NULL,                  -- 'schedule' | 'manual' | 'preview'
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    results     INTEGER NOT NULL DEFAULT 0,
    matched     INTEGER NOT NULL DEFAULT 0,
    grabbed     INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    warning     TEXT,                           -- finished, but some indexers or downloads failed
    log         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS runs_search ON runs(search_id, started_at);
"""


def utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def from_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass(slots=True)
class Search:
    id: int
    name: str
    query: str
    mode: str
    since: datetime
    indexers: list[str]
    categories: list[int]
    resolution: str | None
    min_seeders: int
    max_size_gb: float | None
    must_contain: str
    must_not_contain: str
    strict_match: bool
    enabled: bool
    created_at: datetime
    last_run_at: datetime | None
    next_run_at: datetime | None
    last_status: str | None
    season_search: bool = False

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Search:
        return cls(
            id=row["id"],
            name=row["name"],
            query=row["query"],
            mode=row["mode"],
            since=from_iso(row["since"]) or utcnow(),
            indexers=json.loads(row["indexers"]),
            categories=json.loads(row["categories"]),
            resolution=row["resolution"],
            min_seeders=row["min_seeders"],
            max_size_gb=row["max_size_gb"],
            must_contain=row["must_contain"],
            must_not_contain=row["must_not_contain"],
            strict_match=bool(row["strict_match"]),
            enabled=bool(row["enabled"]),
            created_at=from_iso(row["created_at"]) or utcnow(),
            last_run_at=from_iso(row["last_run_at"]),
            next_run_at=from_iso(row["next_run_at"]),
            last_status=row["last_status"],
            season_search=bool(row["season_search"]),
        )


SEARCH_FIELDS = (
    "name", "query", "mode", "since", "indexers", "categories", "resolution", "min_seeders",
    "max_size_gb", "must_contain", "must_not_contain", "strict_match", "season_search",
    "enabled",
)


class Database:
    """One shared connection. The app runs on a single event loop, so the lock
    only guards against the occasional call from a worker thread."""

    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _migrate(self) -> None:
        """Bring databases created by older versions up to the current schema."""
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(searches)")}
        if "season_search" not in columns:  # added in schema 2
            self.conn.execute("ALTER TABLE searches ADD COLUMN season_search INTEGER NOT NULL DEFAULT 0")
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(runs)")}
        if "warning" not in columns:  # added in schema 3
            self.conn.execute("ALTER TABLE runs ADD COLUMN warning TEXT")
        if self.one("PRAGMA user_version")[0] < 5:
            self._update_keys()

    def _update_keys(self) -> None:
        """Schema 5 keeps non-Latin letters and a show's year in identity keys.

        Only names this can affect are parsed again. Old keys are replaced by their
        new form or kept, so nothing in the history becomes downloadable again.
        """
        with self.tx() as conn:
            for row in conn.execute("SELECT id, title, keys FROM torrents").fetchall():
                title = row["title"]
                if title.isascii() and not re.search(r"(?:19|20)\d{2}", title):
                    continue
                old = json.loads(row["keys"])
                new = parse_release(title).keys
                covered = {split_year(k)[0] for k in new}
                # Old "other:" keys of non-Latin names lost their letters and could match anything.
                stale = "other:" if not title.isascii() else "\0"
                keys = new + [k for k in old if split_year(k)[0] not in covered and not k.startswith(stale)]
                if set(keys) == set(old):
                    continue
                conn.execute("UPDATE torrents SET keys = ? WHERE id = ?", (json.dumps(keys), row["id"]))
                conn.execute("DELETE FROM torrent_keys WHERE torrent_id = ?", (row["id"],))
                conn.executemany(
                    "INSERT OR IGNORE INTO torrent_keys(torrent_id, key) VALUES (?, ?)",
                    [(row["id"], k) for k in keys],
                )

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    def query(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    # ---- settings -------------------------------------------------------

    def get_setting(self, key: str) -> str:
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else config.env_default(key)

    def get_float(self, key: str) -> float:
        try:
            return float(self.get_setting(key))
        except ValueError:
            return float(config.SETTING_DEFAULTS.get(key, "0") or 0)

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # ---- searches -------------------------------------------------------

    def list_searches(self) -> list[Search]:
        rows = self.query("SELECT * FROM searches ORDER BY lower(name)")
        return [Search.from_row(r) for r in rows]

    def get_search(self, search_id: int) -> Search | None:
        row = self.one("SELECT * FROM searches WHERE id = ?", (search_id,))
        return Search.from_row(row) if row else None

    @staticmethod
    def _search_params(values: dict) -> dict:
        params = {k: values[k] for k in SEARCH_FIELDS if k != "season_search"}
        params["season_search"] = values.get("season_search", False)
        params["since"] = to_iso(params["since"])
        params["indexers"] = json.dumps(params["indexers"])
        params["categories"] = json.dumps(params["categories"])
        params["strict_match"] = int(bool(params["strict_match"]))
        params["season_search"] = int(bool(params["season_search"]))
        params["enabled"] = int(bool(params["enabled"]))
        return params

    def create_search(self, values: dict, next_run_at: datetime | None) -> int:
        params = self._search_params(values)
        params["created_at"] = to_iso(utcnow())
        params["next_run_at"] = to_iso(next_run_at)
        cols = ", ".join(params)
        marks = ", ".join(f":{k}" for k in params)
        cur = self.execute(f"INSERT INTO searches ({cols}) VALUES ({marks})", params)
        return int(cur.lastrowid or 0)

    def update_search(self, search_id: int, values: dict) -> None:
        params = self._search_params(values)
        sets = ", ".join(f"{k} = :{k}" for k in params)
        params["id"] = search_id
        self.execute(f"UPDATE searches SET {sets} WHERE id = :id", params)

    def delete_search(self, search_id: int) -> None:
        self.execute("DELETE FROM searches WHERE id = ?", (search_id,))

    def set_enabled(self, search_id: int, enabled: bool) -> None:
        self.execute("UPDATE searches SET enabled = ? WHERE id = ?", (int(enabled), search_id))

    def set_next_run(self, search_id: int, when: datetime | None) -> None:
        self.execute("UPDATE searches SET next_run_at = ? WHERE id = ?", (to_iso(when), search_id))

    def mark_run(self, search_id: int, status: str, when: datetime, next_run: datetime) -> None:
        self.execute(
            "UPDATE searches SET last_run_at = ?, last_status = ?, next_run_at = ? WHERE id = ?",
            (to_iso(when), status, to_iso(next_run), search_id),
        )

    def next_due(self, now: datetime) -> Search | None:
        row = self.one(
            "SELECT * FROM searches WHERE enabled = 1 AND next_run_at IS NOT NULL "
            "AND next_run_at <= ? ORDER BY next_run_at LIMIT 1",
            (to_iso(now),),
        )
        return Search.from_row(row) if row else None

    def searches_without_schedule(self) -> list[Search]:
        rows = self.query("SELECT * FROM searches WHERE enabled = 1 AND next_run_at IS NULL")
        return [Search.from_row(r) for r in rows]

    def grab_counts(self) -> dict[int, int]:
        rows = self.query(
            "SELECT search_id, count(*) AS n FROM torrents WHERE search_id IS NOT NULL GROUP BY search_id"
        )
        return {r["search_id"]: r["n"] for r in rows}

    # ---- torrents -------------------------------------------------------

    def owned_sets(self) -> tuple[set[str], set[str], set[str]]:
        """All identity keys, info hashes and indexer GUIDs grabbed so far."""
        keys = {r["key"] for r in self.query("SELECT key FROM torrent_keys")}
        rows = self.query("SELECT infohash, guid FROM torrents")
        hashes = {r["infohash"] for r in rows if r["infohash"]}
        guids = {r["guid"] for r in rows if r["guid"]}
        return keys, hashes, guids

    def add_torrent(self, record: dict, keys: list[str]) -> int:
        with self.tx() as conn:
            cols = ", ".join(record)
            marks = ", ".join(f":{k}" for k in record)
            cur = conn.execute(
                f"INSERT INTO torrents ({cols}, keys) VALUES ({marks}, :keys)",
                {**record, "keys": json.dumps(keys)},
            )
            torrent_id = int(cur.lastrowid or 0)
            conn.executemany(
                "INSERT OR IGNORE INTO torrent_keys(torrent_id, key) VALUES (?, ?)",
                [(torrent_id, k) for k in keys],
            )
        return torrent_id

    def list_torrents(
        self, *, search_id: int | None = None, text: str = "", limit: int = 100, offset: int = 0
    ) -> tuple[list[sqlite3.Row], int]:
        where, params = ["1 = 1"], []
        if search_id is not None:
            where.append("t.search_id = ?")
            params.append(search_id)
        if text:
            where.append("t.title LIKE ? ESCAPE '\\'")
            escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"%{escaped}%")
        clause = " AND ".join(where)
        total_row = self.one(f"SELECT count(*) AS n FROM torrents t WHERE {clause}", tuple(params))
        rows = self.query(
            f"SELECT t.*, s.name AS search_name FROM torrents t "
            f"LEFT JOIN searches s ON s.id = t.search_id WHERE {clause} "
            f"ORDER BY t.grabbed_at DESC, t.id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        return rows, int(total_row["n"] if total_row else 0)

    def has_infohash(self, infohash: str) -> bool:
        return self.one("SELECT 1 FROM torrents WHERE infohash = ?", (infohash,)) is not None

    def remember_hash(self, indexer: str, guid: str, infohash: str) -> None:
        self.execute(
            "INSERT INTO known_hashes(indexer, guid, infohash) VALUES (?, ?, ?) "
            "ON CONFLICT(indexer, guid) DO UPDATE SET infohash = excluded.infohash",
            (indexer, guid, infohash),
        )

    def is_known_duplicate(self, indexer: str, guid: str) -> bool:
        """The listing leads to a torrent that is (still) in the history."""
        return self.one(
            "SELECT 1 FROM known_hashes k JOIN torrents t ON t.infohash = k.infohash "
            "WHERE k.indexer = ? AND k.guid = ?",
            (indexer, guid),
        ) is not None

    def forget_torrent(self, torrent_id: int) -> None:
        self.execute("DELETE FROM torrents WHERE id = ?", (torrent_id,))

    # ---- runs -----------------------------------------------------------

    def start_run(self, search_id: int, trigger: str) -> int:
        cur = self.execute(
            "INSERT INTO runs(search_id, trigger, started_at) VALUES (?, ?, ?)",
            (search_id, trigger, to_iso(utcnow())),
        )
        return int(cur.lastrowid or 0)

    def finish_run(
        self, run_id: int, *, results: int, matched: int, grabbed: int, error: str | None, log: str,
        warning: str | None = None,
    ) -> None:
        self.execute(
            "UPDATE runs SET finished_at = ?, results = ?, matched = ?, grabbed = ?, error = ?, warning = ?, log = ? "
            "WHERE id = ?",
            (to_iso(utcnow()), results, matched, grabbed, error, warning, log, run_id),
        )
        # Keep the last 50 runs per search.
        self.execute(
            "DELETE FROM runs WHERE search_id = (SELECT search_id FROM runs WHERE id = ?) "
            "AND id NOT IN (SELECT id FROM runs WHERE search_id = (SELECT search_id FROM runs WHERE id = ?) "
            "ORDER BY id DESC LIMIT 50)",
            (run_id, run_id),
        )

    def list_runs(self, search_id: int | None = None, limit: int = 20) -> list[sqlite3.Row]:
        if search_id is None:
            return self.query(
                "SELECT r.*, s.name AS search_name FROM runs r LEFT JOIN searches s ON s.id = r.search_id "
                "ORDER BY r.id DESC LIMIT ?",
                (limit,),
            )
        return self.query(
            "SELECT r.*, s.name AS search_name FROM runs r LEFT JOIN searches s ON s.id = r.search_id "
            "WHERE r.search_id = ? ORDER BY r.id DESC LIMIT ?",
            (search_id, limit),
        )

    def get_run(self, run_id: int) -> sqlite3.Row | None:
        return self.one(
            "SELECT r.*, s.name AS search_name FROM runs r LEFT JOIN searches s ON s.id = r.search_id "
            "WHERE r.id = ?",
            (run_id,),
        )

    def close_orphan_runs(self) -> None:
        """Runs left open by a container restart."""
        self.execute(
            "UPDATE runs SET finished_at = started_at, error = 'Interrupted (app restarted)' "
            "WHERE finished_at IS NULL"
        )
