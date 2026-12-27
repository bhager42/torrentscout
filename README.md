# Torrent Scout

Saved searches over your Jackett indexers. Torrent Scout checks each search about once a day at a
random time, picks the **best-quality copy of each episode or movie** it doesn't have yet, and drops the
`.torrent` (or `.magnet`) file into Deluge's watch folder. Everything it has ever sent is kept in
SQLite, so it never downloads the same thing twice.

- **Everything** mode: backfill the best copy of every match, then keep checking for new ones.
- **New only** mode: only releases published on the indexer after a date (default: when you add the search).
- Query understands quality and season: `The Bear S03 2160p`, `Severance 4K`, `Show S02E05`.
- **Also search each season** (optional, Everything mode): searches `Show S01 2160p`, `Show S02 2160p`, ... one at a
  time, because indexers return a limited number of results (1337x: 4 pages, 80 results; LimeTorrents: 40).
- Per-search indexer and category choice, min seeders, max size, must/must-not words (or `/regex/`).
- **Preview** shows exactly what would be downloaded, and why every other result was skipped, before saving.
- **History** of everything sent to Deluge; **Forget** an entry to allow it again.
- Randomized, spaced-out schedule so indexers don't block you. **Run now** button.
- One password, argon2-hashed; sessions signed; CSRF and login-throttle protection; strict CSP.

## How matching works

Release names are parsed with [guessit](https://github.com/guessit-io/guessit), the same kind of parsing Sonarr/Radarr do.
Each release gets identity keys (`ep:the bear:3:1`, `season:the bear:2`, `movie:dune part 2:2024`, ...).

1. **Title**: strict by default, so `The Bear` matches `The.Bear.S03E01...` but not `The.Bear.Grylls...`.
   Music, books and software fall back to “all query words present”. Untick *Strict title match* for loose keyword matching.
2. **Filters**: season/episode from the query, quality (from the query or the dropdown), publish date (New-only mode),
   seeders, size, words. Theatre cams/telesyncs are always rejected.
3. **Best copy**: ranked by resolution, then source (Remux > Blu-ray > WEB-DL > WEBRip > HDTV), then
   PROPER/REPACK, then seeders.
4. **Never twice**: skipped if the same info-hash, the same indexer GUID, or the same episode/movie is already in History
   (from any search). A season pack covers its episodes; a pack is only taken when no episode of that season is owned and single
   episodes aren't available in a better resolution.

   When a name has no year it counts as any year: owning `Dune.1080p` skips `Dune.2021.1080p` and the other way round, while
   `Dune.1984` and `Dune.2021`, or `Show.1978.S01E01` and `Show.2003.S01E01`, are kept apart.
5. **When something fails**: if a download fails, the next best copy is tried (at most two fallback rounds per run). An indexer
   that fails is left out for the rest of that run and the others still count. Searches show **Warning** when part of a run
   failed and **Error** when nothing could be searched or downloaded.

### Indexer result limits

Jackett only returns the first pages from each site, newest first (1337x: 80 results). To make those count:

- A quality in the query (or picked in the dropdown) is **sent to the indexer**, so `Severance 2160p` only returns 2160p
  releases. `4K`/`UHD` are sent as `2160p`. On a live test, 1337x returned 80 (capped) for `Severance` but all 39 for `Severance 2160p`.
- New-only searches are unaffected by the limit: new releases are always on the first page.
- For a long-running show in Everything mode, tick **Also search each season**. After the main search it looks at which
  seasons appeared, fills the gaps from season 1, skips seasons you already have as a full pack, and searches each one with
  the usual random pauses. It costs one extra request per season (per indexer) on every check, so only turn it on where
  needed. **Preview** runs only the main search and lists the seasons a real run would add.

## Install on TrueNAS SCALE 25.10

### 1. Get the image onto the NAS

**Option A, GitHub (recommended):** push this repo to GitHub. The workflow in `.github/workflows/ci.yml` runs the tests and
publishes `ghcr.io/<your-user>/torrent-scout:latest`. In GitHub → your profile → Packages → torrent-scout → Package settings,
either make the package public or add registry credentials in TrueNAS (Apps → Configuration → Manage Container Image Registries).

**Option B, build on the NAS:** copy the folder to a dataset and, in a TrueNAS shell:

```sh
cd /mnt/POOL/apps-src/torrent-scout && sudo docker build -t torrent-scout:local .
```

then use `image: torrent-scout:local` and add `pull_policy: never` in the YAML.

### 2. Watch folder and Deluge

1. Create a dataset (or folder) for torrent files, e.g. `/mnt/POOL/downloads/watch`, writable by the `apps` user (568).
2. In Deluge: Preferences → Plugins → enable **AutoAdd** → add a watch folder pointing at the same dataset *as mounted in
   the Deluge container*. Set the download location and enable “Delete .torrent after adding” if you like.

### 3. Install the app

Apps → Discover Apps → ⋮ → **Install via YAML**, name it `torrent-scout`, paste [`docker-compose.yml`](docker-compose.yml)
and edit the lines marked `CHANGE` (image, time zone, Jackett URL, watch folder path).
App data (database and session key) lives in a Docker named volume on the apps pool (`/mnt/.ix-apps`).

Open `http://NAS-IP:8585`, choose your password, then go to **Settings** and save the Jackett URL and API key.
Settings shows your configured indexers when the connection works.

## Making Jackett useful

- **URL**: use the NAS IP and port (`http://192.168.1.10:9117`), not `localhost`, because each container has its own localhost.
  Pasting the dashboard URL (`.../UI/Dashboard`) is fine.
- **API key**: top right of the Jackett dashboard.
- **Add indexers** in Jackett (“+ Add indexer”) and use its *Test* button. Torrent Scout searches all configured
  indexers unless you tick specific ones on a search.
- **Cloudflare-protected sites** fail with errors like “challenge detected”. Install the **FlareSolverr** app and set
  *FlareSolverr API URL* (`http://NAS-IP:8191`) at the bottom of the Jackett dashboard.
- Use **Preview** on a search to see per-indexer errors and why each result was taken or skipped. Every run's log is
  under the search → Runs.

## Schedule

Settings → Schedule (defaults): each search every **24 h ± 4 h** at a random minute; **3–15 min** pause between
searches; **10–45 s** between indexers within a search; **3–12 s** between torrent downloads. Only one search talks to
Jackett at a time. After the NAS was off, overdue searches run one by one with those pauses.

## Operations

- **Forgot the password**: `sudo docker exec -it torrent-scout torrent-scout-reset-password`
- **Backup**: the named volume holds `torrent-scout.db` (SQLite, WAL mode). Stop the app, or use `sqlite3 .backup`.
- **Logs**: TrueNAS Apps → torrent-scout → Logs.
- **Reverse proxy/HTTPS**: set `SECURE_COOKIES=true` and `FORWARDED_ALLOW_IPS` to the proxy's IP address, as the app sees it.
  Without a proxy, leave both alone. Don't use `*`: it lets anyone get around the login lockout.

| Env variable | Default | Purpose |
| --- | --- | --- |
| `JACKETT_URL`, `JACKETT_API_KEY` | – | First values for the Settings page |
| `ADMIN_PASSWORD` | – | Sets the password on first start if none is stored |
| `TZ` | UTC | Times shown in the UI |
| `SECURE_COOKIES` | `false` | Only send the session cookie over HTTPS |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Reverse proxy whose `X-Forwarded-*` headers are trusted |
| `DATA_DIR`, `WATCH_DIR` | `/data`, `/watch` | Paths inside the container |
| `INTERVAL_HOURS`, `JITTER_HOURS`, `GAP_MIN_MINUTES`, ... | see Settings | First values for the schedule |

## Development

```sh
uv sync
uv run pytest
DATA_DIR=./data WATCH_DIR=./watch uv run uvicorn torrent_scout.main:create_app --factory --reload --port 8585
podman build -t torrent-scout:dev .   # or docker
```

Code map (`src/torrent_scout/`): `parsing.py` (release names, matching, ranking) → `selector.py` (filters, best copy,
dedup) → `runner.py` (one run: Jackett → choose → `grabber.py` → DB) → `scheduler.py` (random spacing, run-now queue).
`main.py` is the web app (FastAPI + Jinja templates, no build step); `db.py` the SQLite schema.
