"""Jackett client: list configured indexers and search them."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from .magnet import magnet_infohash


class JackettError(Exception):
    pass


class IndexerError(JackettError):
    """One search request failed; Jackett itself may still answer for other indexers."""


@dataclass(slots=True)
class Indexer:
    id: str
    name: str
    type: str = ""


@dataclass(slots=True)
class TorrentResult:
    title: str
    indexer: str
    guid: str | None = None
    link: str | None = None          # Jackett download proxy URL (contains the API key - never log it)
    magnet: str | None = None
    infohash: str | None = None
    details_url: str | None = None
    size: int | None = None
    seeders: int | None = None
    peers: int | None = None
    published: datetime | None = None
    categories: list[int] = field(default_factory=list)


@dataclass(slots=True)
class SearchResponse:
    results: list[TorrentResult]
    errors: list[str]
    indexers_ok: int = 0  # indexers that answered without an error


# Common torznab categories for the search form.
CATEGORIES: dict[int, str] = {
    2000: "Movies",
    5000: "TV",
    5070: "TV / Anime",
    3000: "Audio",
    7000: "Books",
    4000: "PC / Software",
    1000: "Console",
    8000: "Other",
}


def clean_base_url(url: str) -> str:
    """Accept what people paste: 'http://nas:9117/UI/Dashboard' -> 'http://nas:9117'."""
    url = url.strip().rstrip("/")
    url = re.sub(r"/(UI|api)(/.*)?$", "", url, flags=re.I)
    if url and not re.match(r"^https?://", url, re.I):
        url = "http://" + url
    return url


def _parse_date(value: object) -> datetime | None:
    if not isinstance(value, str) or not value or value.startswith("0001-01-01"):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _int(value: object) -> int | None:
    try:
        return int(value) if value is not None else None  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def parse_result(item: dict) -> TorrentResult | None:
    title = (item.get("Title") or "").strip()
    if not title:
        return None
    magnet = item.get("MagnetUri") or None
    infohash = (item.get("InfoHash") or "").strip().lower() or None
    if not infohash and magnet:
        infohash = magnet_infohash(magnet)
    return TorrentResult(
        title=title,
        indexer=item.get("Tracker") or item.get("TrackerId") or "?",
        guid=item.get("Guid") or None,
        link=item.get("Link") or None,
        magnet=magnet,
        infohash=infohash,
        details_url=item.get("Details") or item.get("Comments") or None,
        size=_int(item.get("Size")),
        seeders=_int(item.get("Seeders")),
        peers=_int(item.get("Peers")),
        published=_parse_date(item.get("PublishDate")),
        categories=[c for c in (_int(x) for x in item.get("Category") or []) if c is not None],
    )


def short_error(text: str) -> str:
    """Jackett returns .NET stack traces; keep the readable message and add a hint."""
    first = str(text).strip().splitlines()[0] if str(text).strip() else "unknown error"
    # "Jackett.Common.IndexerException: Exception (1337x): Challenge detected..." -> "Challenge detected..."
    message = re.sub(r"^(?:[\w.]+Exception:\s*)?(?:Exception \([^)]*\):\s*)?", "", first).strip() or first
    if "FlareSolverr" in message:
        message += " (install the FlareSolverr app and set its URL at the bottom of the Jackett dashboard)"
    return message[:300]


class JackettClient:
    def __init__(self, base_url: str, api_key: str, http: httpx.AsyncClient) -> None:
        self.base_url = clean_base_url(base_url)
        self.api_key = api_key.strip()
        self.http = http

    def _check_config(self) -> None:
        if not self.base_url or not self.api_key:
            raise JackettError("Jackett URL and API key are not set (Settings page).")

    async def _get(self, path: str, params: list[tuple[str, str]], timeout: float) -> httpx.Response:
        self._check_config()
        url = f"{self.base_url}{path}"
        try:
            resp = await self.http.get(url, params=[("apikey", self.api_key), *params], timeout=timeout)
        except httpx.TimeoutException as exc:
            raise IndexerError(f"Jackett did not answer within {timeout:.0f}s.") from exc
        except httpx.HTTPError as exc:
            # No connection at all affects every indexer; a dropped one only this request.
            error = JackettError if isinstance(exc, httpx.ConnectError) else IndexerError
            raise error(
                f"Cannot reach Jackett at {self.base_url} ({type(exc).__name__}). "
                "Inside Docker, use the NAS IP address (e.g. http://192.168.1.10:9117), not localhost."
            ) from exc
        if resp.status_code in (401, 403):
            raise JackettError("Jackett rejected the API key (copy it from the top right of the Jackett dashboard).")
        if resp.status_code >= 400:
            raise IndexerError(f"Jackett returned HTTP {resp.status_code} for {path.split('?')[0]}.")
        return resp

    async def indexers(self) -> list[Indexer]:
        resp = await self._get(
            "/api/v2.0/indexers/all/results/torznab/api",
            [("t", "indexers"), ("configured", "true")],
            timeout=30,
        )
        # Stdlib parser: with expat >= 2.4.1 it is not open to entity-expansion
        # attacks and never fetches external entities; the source is your own Jackett anyway.
        if b"<!DOCTYPE" in resp.content[:512].upper():
            raise JackettError("Jackett returned an unexpected document.")
        try:
            root = ElementTree.fromstring(resp.content)
        except ElementTree.ParseError as exc:
            raise JackettError(f"Jackett returned something that is not an indexer list ({exc}).") from exc
        if root.tag == "error":
            raise JackettError(f"Jackett error: {root.get('description') or root.get('code')}")
        found = []
        for node in root.iter("indexer"):
            ident = node.get("id")
            if not ident:
                continue
            title = node.findtext("title") or ident
            found.append(Indexer(id=ident, name=title, type=node.findtext("type") or ""))
        return sorted(found, key=lambda i: i.name.lower())

    async def search(self, query: str, indexer: str = "all", categories: list[int] | None = None) -> SearchResponse:
        params = [("Query", query)]
        params += [("Category[]", str(c)) for c in categories or []]
        resp = await self._get(f"/api/v2.0/indexers/{indexer}/results", params, timeout=180)
        try:
            data = resp.json()
        except ValueError as exc:
            raise IndexerError("Jackett returned an invalid search response.") from exc
        results = [r for r in (parse_result(i) for i in data.get("Results") or []) if r]
        errors = []
        indexers = data.get("Indexers") or []
        for ix in indexers:
            if ix.get("Error"):
                errors.append(f"{ix.get('Name') or ix.get('ID')}: {short_error(ix['Error'])}")
        return SearchResponse(results=results, errors=errors, indexers_ok=len(indexers) - len(errors))
