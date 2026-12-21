from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from torrent_scout.db import Database


def bencoded_torrent(name: str) -> bytes:
    info = (
        b"d6:lengthi1000e4:name" + str(len(name)).encode() + b":" + name.encode()
        + b"12:piece lengthi16384e6:pieces20:" + b"x" * 20 + b"e"
    )
    return b"d8:announce16:http://tracker/a4:info" + info + b"e"


class FakeJackett:
    """Enough of Jackett's API for the app: indexer list, JSON search, downloads."""

    def __init__(self) -> None:
        self.results: list[dict] = []
        self.searches: list[dict] = []
        self.downloads: list[str] = []
        self.magnet_redirect: set[str] = set()

    def add(self, title: str, **extra) -> None:
        self.results.append({
            "Title": title, "Guid": f"guid-{title}", "Link": f"http://jackett:9117/dl/{title}?jackett_apikey=k",
            "Tracker": "TestTracker", "TrackerId": "testtracker", "Seeders": 20, "Size": 2 * 1024**3,
            "PublishDate": "2026-12-01T10:00:00+00:00", "Category": [5000], **extra,
        })

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        params = parse_qs(url.query)
        if url.path.endswith("/torznab/api"):
            if params.get("apikey") != ["k"]:
                return httpx.Response(401)
            return httpx.Response(200, text=(
                '<?xml version="1.0"?><indexers>'
                '<indexer id="testtracker" configured="true"><title>TestTracker</title><type>public</type></indexer>'
                '<indexer id="other" configured="true"><title>Other</title><type>private</type></indexer>'
                "</indexers>"
            ))
        if url.path.endswith("/results"):
            if params.get("apikey") != ["k"]:
                return httpx.Response(401)
            self.searches.append({"path": url.path, **params})
            return httpx.Response(200, text=json.dumps({"Results": self.results, "Indexers": []}))
        if url.path.startswith("/dl/"):
            title = url.path.removeprefix("/dl/")
            self.downloads.append(title)
            if title in self.magnet_redirect:
                return httpx.Response(302, headers={"location": f"magnet:?xt=urn:btih:{'b' * 40}&dn={title}"})
            return httpx.Response(200, content=bencoded_torrent(title))
        return httpx.Response(404)


@pytest.fixture
def fake_jackett() -> FakeJackett:
    return FakeJackett()


@pytest.fixture
def http(fake_jackett: FakeJackett):
    return httpx.AsyncClient(transport=httpx.MockTransport(fake_jackett.handler))


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "test.db")
    database.set_setting("jackett_url", "http://jackett:9117")
    database.set_setting("jackett_api_key", "k")
    for key in ("gap_min_minutes", "gap_max_minutes", "grab_delay_min_seconds", "grab_delay_max_seconds",
                "indexer_delay_min_seconds", "indexer_delay_max_seconds"):
        database.set_setting(key, "0")
    yield database
    database.close()
