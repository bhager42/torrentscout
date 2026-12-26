"""Fetch a chosen result and drop it in Deluge's watch folder.

Deluge's AutoAdd plugin picks up ``*.torrent`` files and ``*.magnet`` files
(a text file holding the magnet URI).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import httpx

from .jackett import TorrentResult
from .magnet import magnet_infohash, torrent_infohash

MAX_TORRENT_BYTES = 20 * 1024 * 1024


class GrabError(Exception):
    pass


@dataclass(slots=True)
class Payload:
    kind: str            # 'torrent' | 'magnet'
    data: bytes
    infohash: str | None


async def fetch(http: httpx.AsyncClient, result: TorrentResult) -> Payload:
    """Download the .torrent through Jackett, following redirects by hand because
    some indexers redirect to a magnet link."""
    if result.link:
        url = result.link
        for _ in range(6):
            try:
                resp = await http.get(url, follow_redirects=False, timeout=60)
            except httpx.HTTPError as exc:
                if result.magnet:
                    break
                raise GrabError(f"download failed ({type(exc).__name__})") from exc
            if resp.is_redirect:
                location = resp.headers.get("location", "")
                if location.lower().startswith("magnet:"):
                    return _magnet_payload(location)
                url = urljoin(url, location)
                continue
            if resp.status_code >= 400:
                if result.magnet:
                    break
                raise GrabError(f"indexer returned HTTP {resp.status_code}")
            data = resp.content
            if len(data) > MAX_TORRENT_BYTES:
                raise GrabError("torrent file is unreasonably large")
            if data[:1] != b"d":
                if data.lstrip().lower().startswith(b"magnet:"):
                    return _magnet_payload(data.strip().decode("utf-8", "replace"))
                if result.magnet:
                    break
                raise GrabError("indexer did not return a torrent file (login expired or Cloudflare?)")
            try:
                return Payload("torrent", data, torrent_infohash(data))
            except (ValueError, IndexError) as exc:
                raise GrabError(f"invalid torrent file ({exc})") from exc
        else:
            if not result.magnet:
                raise GrabError("too many redirects")
    if result.magnet:
        return _magnet_payload(result.magnet)
    raise GrabError("no download link")


def _magnet_payload(uri: str) -> Payload:
    return Payload("magnet", (uri.strip() + "\n").encode(), magnet_infohash(uri))


def safe_filename(title: str, limit: int = 150, max_bytes: int = 200) -> str:
    """File systems limit names to 255 *bytes*; max_bytes leaves room for the hash,
    extension and temporary-file affixes added by write_to_watch."""
    name = re.sub(r"[^\w.\- \[\]()]+", "_", title, flags=re.UNICODE).strip(" ._")
    name = name[:limit].encode()[:max_bytes].decode(errors="ignore").rstrip(" ._")
    return name or "torrent"


def write_to_watch(watch_dir: Path, title: str, payload: Payload) -> str:
    """Write atomically (temp name, then rename) so Deluge never sees half a file."""
    watch_dir.mkdir(parents=True, exist_ok=True)
    ext = ".torrent" if payload.kind == "torrent" else ".magnet"
    suffix = f"-{payload.infohash[:8]}" if payload.infohash else ""
    final = watch_dir / f"{safe_filename(title)}{suffix}{ext}"
    n = 1
    while final.exists():
        n += 1
        final = watch_dir / f"{safe_filename(title)}{suffix}-{n}{ext}"
    tmp = watch_dir / f".{final.name}.part"
    try:
        tmp.write_bytes(payload.data)
        try:
            os.chmod(tmp, 0o664)  # so Deluge (same group) can read and remove it
        except OSError:
            # TrueNAS datasets with an NFSv4 ACL (aclmode=restricted, the SMB preset) refuse
            # chmod with EPERM; the ACL inherited from the folder already decides access.
            pass
        os.replace(tmp, final)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return final.name
