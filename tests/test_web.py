import pytest
from fastapi.testclient import TestClient

from torrent_scout.db import utcnow
from torrent_scout.main import create_app

ORIGIN = {"origin": "http://testserver"}


@pytest.fixture
def client(db, http, tmp_path):
    app = create_app(db, http, data_dir=tmp_path / "data", watch_dir=tmp_path / "watch", start_scheduler=False)
    with TestClient(app, follow_redirects=False) as c:
        yield c


def sign_in(client, password="correct horse battery"):
    r = client.post("/setup", data={"password": password, "confirm": password}, headers=ORIGIN)
    assert r.status_code == 303


def test_setup_then_login_required(client):
    assert client.get("/").headers["location"] == "/setup"
    sign_in(client)
    assert client.get("/").status_code == 200
    client.post("/logout", headers=ORIGIN)
    assert client.get("/").headers["location"] == "/login"
    assert client.post("/login", data={"password": "nope"}, headers=ORIGIN).status_code == 401
    assert client.post("/login", data={"password": "correct horse battery"}, headers=ORIGIN).status_code == 303
    assert client.get("/history").status_code == 200


def test_short_password_rejected(client):
    r = client.post("/setup", data={"password": "short", "confirm": "short"}, headers=ORIGIN)
    assert r.status_code == 400


def test_cross_site_post_blocked(client):
    sign_in(client)
    r = client.post("/searches", data={"query": "x"}, headers={"origin": "http://evil.example"})
    assert r.status_code == 403
    assert client.post("/searches", data={"query": "x"}).status_code == 403


def test_login_throttle(client):
    sign_in(client)
    client.post("/logout", headers=ORIGIN)
    for _ in range(5):
        client.post("/login", data={"password": "wrong"}, headers=ORIGIN)
    r = client.post("/login", data={"password": "correct horse battery"}, headers=ORIGIN)
    assert r.status_code == 429


def test_create_preview_and_edit_search(client, fake_jackett):
    sign_in(client)
    fake_jackett.add("Show.S01E01.2160p.WEB-DL")
    fake_jackett.add("Show.S01E01.1080p.WEB-DL")
    page = client.get("/searches/new?q=Show")
    assert page.status_code == 200
    assert "Could not load indexers" not in page.text, page.text.split("Could not load indexers")[1][:300]
    assert "TestTracker" in page.text

    form = {"query": "Show 2160p", "mode": "all", "min_seeders": "1", "strict_match": "on"}
    preview = client.post("/searches", data={**form, "action": "preview"}, headers=ORIGIN)
    assert preview.status_code == 200
    assert "Show.S01E01.2160p.WEB-DL" in preview.text and "would be downloaded" in preview.text
    assert client.app.state.db.list_searches() == []

    saved = client.post("/searches", data={**form, "action": "save"}, headers=ORIGIN)
    assert saved.status_code == 303
    search = client.app.state.db.list_searches()[0]
    assert search.query == "Show 2160p" and search.next_run_at is not None
    assert client.get(saved.headers["location"]).status_code == 200

    edit = client.post(f"/searches/{search.id}", data={**form, "mode": "new", "since": "2026-12-01T00:00",
                                                       "action": "save", "indexers": ["testtracker"]}, headers=ORIGIN)
    assert edit.status_code == 303
    search = client.app.state.db.get_search(search.id)
    assert search.mode == "new" and search.indexers == ["testtracker"]
    assert not search.season_search

    edit = client.post(f"/searches/{search.id}", data={**form, "action": "save", "season_search": "on"},
                       headers=ORIGIN)
    assert edit.status_code == 303
    assert client.app.state.db.get_search(search.id).season_search
    assert "also searches each season" in client.get(f"/searches/{search.id}").text

    assert client.post(f"/searches/{search.id}/toggle", headers=ORIGIN).status_code == 303
    assert not client.app.state.db.get_search(search.id).enabled
    assert client.post(f"/searches/{search.id}/delete", headers=ORIGIN).status_code == 303
    assert client.app.state.db.list_searches() == []


def test_settings_pages(client):
    sign_in(client)
    page = client.get("/settings")
    assert page.status_code == 200
    assert 'flash-error' not in page.text, page.text.split('flash-error')[1][:300]
    assert "2 configured indexers" in page.text
    r = client.post("/settings/jackett", data={"jackett_url": "http://jackett:9117/UI/Dashboard", "jackett_api_key": ""},
                    headers=ORIGIN)
    assert r.status_code == 303
    assert client.app.state.db.get_setting("jackett_url") == "http://jackett:9117"
    assert client.app.state.db.get_setting("jackett_api_key") == "k"  # kept when left empty
    r = client.post("/settings/password", data={"current": "correct horse battery", "password": "another long pw",
                                                 "confirm": "another long pw"}, headers=ORIGIN)
    assert r.status_code == 303
    assert client.get("/").status_code == 200  # this session stays signed in


def test_security_headers_and_health(client):
    assert client.get("/healthz").json() == {"ok": True}
    sign_in(client)
    r = client.get("/")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_indexer_cache_fetches_first_time_even_just_after_boot(monkeypatch):
    import asyncio

    from torrent_scout import main

    monkeypatch.setattr(main.time, "monotonic", lambda: 5.0)  # machine up for 5 seconds

    class Client:
        async def indexers(self):
            return ["x"]

    items, error = asyncio.run(main.IndexerCache().get(Client()))
    assert items == ["x"] and error is None


def test_httpx_does_not_log_request_urls():
    """httpx logs full URLs at INFO, and Jackett URLs contain the API key."""
    import logging

    import torrent_scout.main  # noqa: F401 - importing it configures logging

    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


def test_run_problems_are_shown(client, fake_jackett):
    from tests.test_runner import new_search

    sign_in(client)
    db = client.app.state.db
    search_id = new_search(db)
    run_id = db.start_run(search_id, "manual")
    db.finish_run(run_id, results=1, matched=1, grabbed=0, error=None, warning="1337x is down", log="")
    db.mark_run(search_id, "Warning: Nothing new; 1337x is down", utcnow(), utcnow())
    for path in ("/", f"/searches/{search_id}", f"/runs/{run_id}"):
        assert "1337x is down" in client.get(path).text, path
    assert "badge-warn" in client.get("/").text


def test_container_does_not_trust_forwarded_headers_from_everyone():
    """Trusting X-Forwarded-For from any client lets it dodge the login lockout."""
    from pathlib import Path

    dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text()
    command = next(line for line in dockerfile.splitlines() if line.startswith("CMD"))
    assert "uvicorn" in command and "forwarded-allow-ips" not in command


def test_page_shows_the_project_version(client):
    import tomllib
    from pathlib import Path

    project = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())["project"]
    page = client.get("/setup").text
    assert f"Torrent Scout {project['version']}</footer>" in page
    assert f"app.css?v={project['version']}" in page  # makes browsers load the new stylesheet
