"""Web app: FastAPI + server-rendered Jinja templates."""

from __future__ import annotations

import logging
import math
import os
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, auth, config
from .db import Database, Search, from_iso, utcnow
from .jackett import CATEGORIES, Indexer, JackettClient, JackettError, clean_base_url
from .parsing import RESOLUTION_CHOICES, parse_query
from .runner import Runner
from .scheduler import Scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs every request URL at INFO, and Jackett URLs contain the API key.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("torrent_scout")

HERE = Path(__file__).parent
PUBLIC_PATHS = ("/login", "/setup", "/static/", "/healthz")
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


# ---------------------------------------------------------------------------
# Template helpers


def fmt_local(value: datetime | str | None, with_date: bool = True) -> str:
    dt = from_iso(value) if isinstance(value, str) else value
    if dt is None:
        return "-"
    local = dt.astimezone()
    return local.strftime("%Y-%m-%d %H:%M" if with_date else "%H:%M")


def fmt_relative(value: datetime | str | None) -> str:
    dt = from_iso(value) if isinstance(value, str) else value
    if dt is None:
        return ""
    seconds = (dt - utcnow()).total_seconds()
    future = seconds > 0
    s = abs(seconds)
    if s < 60:
        text = "under a minute"
    elif s < 3600:
        text = f"{int(s // 60)} min"
    elif s < 86400:
        text = f"{int(s // 3600)} h {int(s % 3600 // 60)} min"
    else:
        text = f"{int(s // 86400)} d {int(s % 86400 // 3600)} h"
    return f"in {text}" if future else f"{text} ago"


def fmt_size(value: int | None) -> str:
    if not value:
        return "-"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = min(int(math.log(value, 1024)), len(units) - 1)
    return f"{value / 1024**i:.1f} {units[i]}" if i else f"{value} B"


templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["local"] = fmt_local
templates.env.filters["relative"] = fmt_relative
templates.env.filters["size"] = fmt_size
templates.env.globals["version"] = __version__
templates.env.globals["CATEGORIES"] = CATEGORIES
templates.env.globals["RESOLUTIONS"] = RESOLUTION_CHOICES


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session.setdefault("flash", []).append({"message": message, "kind": kind})


def render(request: Request, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    context.setdefault("flashes", request.session.pop("flash", []) if "session" in request.scope else [])
    context.setdefault("signed_in", bool(request.scope.get("session", {}).get("auth")))
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def back(request: Request, default: str) -> RedirectResponse:
    """Redirect to the page the form was on (path only, never another host)."""
    ref = urlsplit(request.headers.get("referer") or "")
    path = ref.path if ref.path.startswith("/") and not ref.path.startswith("//") else ""
    return redirect(f"{path}?{ref.query}" if path and ref.query else path or default)


# ---------------------------------------------------------------------------
# Forms


def _float_or_none(value: str) -> float | None:
    value = value.strip()
    if not value:
        return None
    number = float(value)
    return number if number > 0 else None


async def search_values(request: Request, existing: Search | None = None) -> tuple[dict, list[str]]:
    form = await request.form()
    errors: list[str] = []
    query = str(form.get("query", "")).strip()
    if not query:
        errors.append("Enter a search query.")
    mode = str(form.get("mode", "all"))
    if mode not in ("all", "new"):
        mode = "all"
    since = existing.since if existing else utcnow()
    since_text = str(form.get("since", "")).strip()
    if mode == "new" and since_text:
        try:
            local = datetime.fromisoformat(since_text)
            since = (local if local.tzinfo else local.astimezone()).astimezone(UTC)
        except ValueError:
            errors.append("The start date is not valid.")
    resolution = str(form.get("resolution", "")).strip() or None
    if resolution and resolution not in RESOLUTION_CHOICES:
        resolution = None
    try:
        min_seeders = max(int(str(form.get("min_seeders", "1")).strip() or 0), 0)
    except ValueError:
        min_seeders = 1
        errors.append("Minimum seeders must be a whole number.")
    try:
        max_size = _float_or_none(str(form.get("max_size_gb", "")))
    except ValueError:
        max_size = None
        errors.append("Maximum size must be a number (GB).")
    indexers = [str(i) for i in form.getlist("indexers") if str(i) and str(i) != "all"]
    categories = sorted({int(c) for c in form.getlist("categories") if str(c).isdigit()})
    values = {
        "name": str(form.get("name", "")).strip() or query,
        "query": query,
        "mode": mode,
        "since": since,
        "indexers": indexers,
        "categories": categories,
        "resolution": resolution,
        "min_seeders": min_seeders,
        "max_size_gb": max_size,
        "must_contain": str(form.get("must_contain", "")).strip(),
        "must_not_contain": str(form.get("must_not_contain", "")).strip(),
        "strict_match": form.get("strict_match") == "on",
        "season_search": form.get("season_search") == "on",
        "enabled": existing.enabled if existing else True,
        "run_now": form.get("run_now") == "on",
        "action": str(form.get("action", "save")),
    }
    return values, errors


def search_from_values(values: dict, search_id: int = 0) -> Search:
    now = utcnow()
    return Search(
        id=search_id, name=values["name"], query=values["query"], mode=values["mode"], since=values["since"],
        indexers=values["indexers"], categories=values["categories"], resolution=values["resolution"],
        min_seeders=values["min_seeders"], max_size_gb=values["max_size_gb"],
        must_contain=values["must_contain"], must_not_contain=values["must_not_contain"],
        strict_match=values["strict_match"], enabled=values["enabled"], created_at=now,
        last_run_at=None, next_run_at=None, last_status=None,
        season_search=values.get("season_search", False),
    )


def blank_search() -> Search:
    return search_from_values({
        "name": "", "query": "", "mode": "all", "since": utcnow(), "indexers": [], "categories": [],
        "resolution": None, "min_seeders": 1, "max_size_gb": None, "must_contain": "",
        "must_not_contain": "", "strict_match": True, "enabled": True,
    })


# ---------------------------------------------------------------------------
# App


class IndexerCache:
    def __init__(self) -> None:
        self.items: list[Indexer] = []
        self.error: str | None = None
        self.fetched: float | None = None  # monotonic time of the last fetch

    async def get(self, client: JackettClient, force: bool = False) -> tuple[list[Indexer], str | None]:
        age = None if self.fetched is None else time.monotonic() - self.fetched
        if force or age is None or age > 600 or (self.error and age > 30):
            try:
                self.items, self.error = await client.indexers(), None
            except JackettError as exc:
                self.error = str(exc)
            self.fetched = time.monotonic()
        return self.items, self.error


def create_app(
    db: Database | None = None,
    http: httpx.AsyncClient | None = None,
    *,
    data_dir: Path | None = None,
    watch_dir: Path | None = None,
    start_scheduler: bool | None = None,
) -> FastAPI:
    data_dir = data_dir or config.DATA_DIR
    watch_dir = watch_dir or config.WATCH_DIR
    database = db or Database(data_dir / "torrent-scout.db")
    if config.ADMIN_PASSWORD and not auth.has_password(database):
        auth.set_password(database, config.ADMIN_PASSWORD)
        log.info("admin password set from ADMIN_PASSWORD")
    throttle = auth.LoginThrottle()
    indexer_cache = IndexerCache()
    run_scheduler = config.SCHEDULER_ENABLED if start_scheduler is None else start_scheduler

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        client = http or httpx.AsyncClient(
            headers={"User-Agent": f"TorrentScout/{__version__}"}, follow_redirects=False
        )
        runner = Runner(database, client, watch_dir)
        scheduler = Scheduler(database, runner)
        app.state.http, app.state.runner, app.state.scheduler = client, runner, scheduler
        if run_scheduler:
            scheduler.start()
        log.info("Torrent Scout %s - data %s, watch folder %s", __version__, data_dir, watch_dir)
        try:
            yield
        finally:
            await scheduler.stop()
            if http is None:
                await client.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db = database
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def scheduler(request: Request) -> Scheduler:
        return request.app.state.scheduler

    def jackett(request: Request) -> JackettClient:
        return request.app.state.runner.jackett()

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "?"

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            # CSRF: browsers always send Origin on form POSTs; it must be this site.
            source = request.headers.get("origin") or request.headers.get("referer") or ""
            host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
            if not source or urlsplit(source).netloc != host.split(",")[0].strip():
                return Response("Cross-site request blocked.", status_code=403)
        if not path.startswith(PUBLIC_PATHS):
            if not auth.has_password(database):
                return redirect("/setup")
            session = request.session
            if not session.get("auth") or session.get("pv") != auth.password_version(database):
                session.clear()
                if path.startswith("/api/"):
                    return JSONResponse({"error": "signed out"}, status_code=401)
                return redirect("/login")
        response = await call_next(request)
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        if not path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=auth.session_secret(data_dir),
        session_cookie="ts_session",
        max_age=30 * 24 * 3600,
        same_site="lax",
        https_only=config.SECURE_COOKIES,
    )

    # ---- auth ---------------------------------------------------------------

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    @app.get("/setup", response_class=HTMLResponse)
    async def setup_form(request: Request):
        if auth.has_password(database):
            return redirect("/login")
        return render(request, "setup.html", min_length=auth.MIN_PASSWORD_LENGTH)

    @app.post("/setup")
    async def setup(request: Request):
        if auth.has_password(database):
            return redirect("/login")
        form = await request.form()
        password = str(form.get("password", ""))
        if password != str(form.get("confirm", "")):
            return render(request, "setup.html", 400, error="The passwords differ.",
                          min_length=auth.MIN_PASSWORD_LENGTH)
        try:
            auth.set_password(database, password)
        except ValueError as exc:
            return render(request, "setup.html", 400, error=str(exc), min_length=auth.MIN_PASSWORD_LENGTH)
        request.session.update(auth=True, pv=auth.password_version(database))
        flash(request, "Password saved. Next: connect Jackett.")
        return redirect("/settings")

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        if not auth.has_password(database):
            return redirect("/setup")
        return render(request, "login.html")

    @app.post("/login")
    async def login(request: Request):
        ip = client_ip(request)
        if wait := throttle.retry_after(ip):
            return render(request, "login.html", 429, error=f"Too many attempts. Try again in {wait // 60 + 1} min.")
        form = await request.form()
        if not auth.verify_password(database, str(form.get("password", ""))):
            throttle.failed(ip)
            log.warning("failed login from %s", ip)
            return render(request, "login.html", 401, error="Wrong password.")
        throttle.succeeded(ip)
        request.session.clear()
        request.session.update(auth=True, pv=auth.password_version(database))
        return redirect("/")

    @app.post("/logout")
    async def logout(request: Request):
        request.session.clear()
        return redirect("/login")

    # ---- dashboard & searches -----------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        sched = scheduler(request)
        searches = database.list_searches()
        return render(
            request, "dashboard.html",
            searches=searches, counts=database.grab_counts(), busy={s.id: sched.is_busy(s.id) for s in searches},
            runs=database.list_runs(limit=8), jackett_ready=bool(database.get_setting("jackett_api_key")),
        )

    async def form_page(request: Request, search: Search, errors: list[str] | None = None, status: int = 200,
                        preview=None, run_now: bool = True):
        indexers, ix_error = await indexer_cache.get(jackett(request))
        return render(
            request, "search_form.html", status, search=search, errors=errors or [], indexers=indexers,
            indexer_error=ix_error, preview=preview, run_now=run_now,
            detected=parse_query(search.query, search.resolution) if search.query else None,
        )

    @app.get("/searches/new", response_class=HTMLResponse)
    async def new_search(request: Request):
        search = blank_search()
        if q := request.query_params.get("q"):
            search.query = q
        return await form_page(request, search)

    async def save_or_preview(request: Request, existing: Search | None):
        values, errors = await search_values(request, existing)
        candidate = search_from_values(values, existing.id if existing else 0)
        if errors:
            return await form_page(request, candidate, errors, 400, run_now=values["run_now"])
        if values["action"] == "preview":
            outcome = await scheduler(request).preview(candidate)
            return await form_page(request, candidate, preview=outcome, run_now=values["run_now"])
        sched = scheduler(request)
        if existing:
            database.update_search(existing.id, values)
            search_id = existing.id
            flash(request, "Search updated.")
        else:
            search_id = database.create_search(values, sched.first_run_time())
            flash(request, "Search saved.")
        if values["run_now"]:
            sched.run_now(search_id)
            flash(request, "Running it now. Refresh in a moment to see the results.")
        return redirect(f"/searches/{search_id}")

    @app.post("/searches")
    async def create_search(request: Request):
        return await save_or_preview(request, None)

    def load(search_id: int) -> Search:
        search = database.get_search(search_id)
        if search is None:
            raise HTTPException(404, "Search not found")
        return search

    @app.get("/searches/{search_id}", response_class=HTMLResponse)
    async def search_detail(request: Request, search_id: int):
        search = load(search_id)
        torrents, total = database.list_torrents(search_id=search_id, limit=200)
        return render(
            request, "search_detail.html", search=search, torrents=torrents, total=total,
            runs=database.list_runs(search_id, limit=15), busy=scheduler(request).is_busy(search_id),
            spec=parse_query(search.query, search.resolution),
        )

    @app.get("/searches/{search_id}/edit", response_class=HTMLResponse)
    async def edit_search(request: Request, search_id: int):
        return await form_page(request, load(search_id), run_now=False)

    @app.post("/searches/{search_id}")
    async def update_search(request: Request, search_id: int):
        return await save_or_preview(request, load(search_id))

    @app.post("/searches/{search_id}/run")
    async def run_search(request: Request, search_id: int):
        search = load(search_id)
        scheduler(request).run_now(search.id)
        flash(request, f"'{search.name}' is queued to run now.")
        return back(request, f"/searches/{search_id}")

    @app.post("/searches/{search_id}/toggle")
    async def toggle_search(request: Request, search_id: int):
        search = load(search_id)
        database.set_enabled(search_id, not search.enabled)
        if not search.enabled and (search.next_run_at is None or search.next_run_at < utcnow()):
            database.set_next_run(search_id, scheduler(request).first_run_time())
        flash(request, f"'{search.name}' {'paused' if search.enabled else 'resumed'}.")
        return back(request, "/")

    @app.post("/searches/{search_id}/delete")
    async def delete_search(request: Request, search_id: int):
        search = load(search_id)
        database.delete_search(search_id)
        flash(request, f"Deleted '{search.name}'. Its download history is kept.")
        return redirect("/")

    # ---- history & runs -------------------------------------------------------

    @app.get("/history", response_class=HTMLResponse)
    async def history(request: Request):
        text = request.query_params.get("q", "").strip()
        try:
            page = max(int(request.query_params.get("page", "1")), 1)
        except ValueError:
            page = 1
        per_page = 100
        rows, total = database.list_torrents(text=text, limit=per_page, offset=(page - 1) * per_page)
        return render(request, "history.html", torrents=rows, total=total, q=text, page=page,
                      pages=max(math.ceil(total / per_page), 1))

    @app.post("/torrents/{torrent_id}/forget")
    async def forget(request: Request, torrent_id: int):
        database.forget_torrent(torrent_id)
        flash(request, "Forgotten. It can be downloaded again on the next run.")
        return back(request, "/history")

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    async def run_detail(request: Request, run_id: int):
        run = database.get_run(run_id)
        if run is None:
            raise HTTPException(404, "Run not found")
        return render(request, "run.html", run=run, lines=(run["log"] or "").splitlines())

    @app.get("/api/status")
    async def status(request: Request):
        sched = scheduler(request)
        return {"running": sched.running, "queued": list(sched.queued)}

    # ---- settings -------------------------------------------------------------

    setting_keys = [k for k in config.SETTING_DEFAULTS if k not in ("jackett_url", "jackett_api_key")]

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        indexers, ix_error = ([], None)
        if database.get_setting("jackett_api_key"):
            indexers, ix_error = await indexer_cache.get(jackett(request))
        return render(
            request, "settings.html",
            jackett_url=database.get_setting("jackett_url"),
            has_api_key=bool(database.get_setting("jackett_api_key")),
            values={k: database.get_setting(k) for k in setting_keys},
            indexers=indexers, indexer_error=ix_error, watch_dir=watch_dir,
            watch_ok=watch_dir.is_dir() and _writable(watch_dir),
            min_length=auth.MIN_PASSWORD_LENGTH,
        )

    @app.post("/settings/jackett")
    async def save_jackett(request: Request):
        form = await request.form()
        url = clean_base_url(str(form.get("jackett_url", "")))
        database.set_setting("jackett_url", url)
        if key := str(form.get("jackett_api_key", "")).strip():
            database.set_setting("jackett_api_key", key)
        indexers, error = await indexer_cache.get(jackett(request), force=True)
        if error:
            flash(request, error, "error")
        else:
            flash(request, f"Connected to Jackett: {len(indexers)} configured indexers.")
        return redirect("/settings")

    @app.post("/settings/schedule")
    async def save_schedule(request: Request):
        form = await request.form()
        for key in setting_keys:
            raw = str(form.get(key, "")).strip()
            try:
                number = float(raw)
            except ValueError:
                flash(request, f"'{raw}' is not a number.", "error")
                return redirect("/settings")
            database.set_setting(key, f"{max(number, 0):g}")
        flash(request, "Schedule saved. It applies from each search's next run.")
        return redirect("/settings")

    @app.post("/settings/password")
    async def change_password(request: Request):
        form = await request.form()
        if not auth.verify_password(database, str(form.get("current", ""))):
            flash(request, "The current password is wrong.", "error")
            return redirect("/settings")
        new = str(form.get("password", ""))
        if new != str(form.get("confirm", "")):
            flash(request, "The new passwords differ.", "error")
            return redirect("/settings")
        try:
            auth.set_password(database, new)
        except ValueError as exc:
            flash(request, str(exc), "error")
            return redirect("/settings")
        request.session.update(auth=True, pv=auth.password_version(database))
        flash(request, "Password changed. Other sessions are signed out.")
        return redirect("/settings")

    return app


def _writable(path: Path) -> bool:
    return os.access(path, os.W_OK)

