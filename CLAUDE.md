# Torrent Scout — Claude Code guide

Self-hosted app (Docker on TrueNAS SCALE 25.10, custom YAML app) that runs saved Jackett searches on a randomized
schedule and writes the best new `.torrent`/`.magnet` files to a Deluge AutoAdd watch folder. See README.md.

## Commands

```sh
uv sync                     # install
uv run pytest -q            # all tests (fast, no network) — run after every change
uvx ruff check src tests    # lint
DATA_DIR=./data WATCH_DIR=./watch SCHEDULER_ENABLED=false uv run uvicorn torrent_scout.main:create_app --factory --reload --port 8585
podman build -t torrent-scout:dev .
```

## Rules

- Python 3.14, FastAPI, Jinja templates, SQLite (stdlib `sqlite3`). No frontend build step; JS is progressive
  enhancement only (`static/app.js`), and the CSP forbids inline scripts/styles.
- Matching/ranking/dedup logic lives in `parsing.py` + `selector.py` and must stay pure (no I/O) and covered by tests.
- Never re-download: anything in `torrents`/`torrent_keys` is skipped by info-hash, GUID or identity key, across all searches.
- Be gentle with indexers: one search at a time, random gaps (Settings), no tight retry loops.
- The Jackett download `Link` contains the API key: never log or store it.
- Container runs as 568:568 with a read-only root filesystem; only `/data` and `/watch` are writable.
