"""Info-hash helpers for magnet links and .torrent files."""

from __future__ import annotations

import base64
import hashlib
import re
from urllib.parse import parse_qs, urlsplit


def magnet_infohash(uri: str) -> str | None:
    """Lower-case hex info hash from a magnet URI, or None."""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    if parts.scheme.lower() != "magnet":
        return None
    for xt in parse_qs(parts.query).get("xt", []):
        m = re.fullmatch(r"urn:btih:([0-9a-zA-Z]+)", xt)
        if m:
            value = m.group(1)
            if len(value) == 40 and re.fullmatch(r"[0-9a-fA-F]{40}", value):
                return value.lower()
            if len(value) == 32:
                try:
                    return base64.b32decode(value.upper()).hex()
                except ValueError:
                    return None
        m = re.fullmatch(r"urn:btmh:([0-9a-fA-F]+)", xt)
        if m:
            return m.group(1).lower()
    return None


def _skip(data: bytes, i: int, depth: int = 0) -> int:
    """Index just past the bencoded value that starts at i."""
    if depth > 64:
        raise ValueError("bencode nested too deep")
    c = data[i : i + 1]
    if c == b"i":
        return data.index(b"e", i) + 1
    if c in (b"l", b"d"):
        i += 1
        while data[i : i + 1] != b"e":
            if i >= len(data):
                raise ValueError("unterminated list")
            i = _skip(data, i, depth + 1)
        return i + 1
    if c.isdigit():
        colon = data.index(b":", i)
        end = colon + 1 + int(data[i:colon])
        if end > len(data):
            raise ValueError("string past end")
        return end
    raise ValueError(f"bad bencode at {i}")


def torrent_infohash(data: bytes) -> str:
    """SHA-1 of the bencoded info dictionary (the v1 info hash)."""
    if data[:1] != b"d":
        raise ValueError("not a torrent file")
    i = 1
    while data[i : i + 1] != b"e":
        if i >= len(data):
            raise ValueError("unterminated dictionary")
        colon = data.index(b":", i)
        n = int(data[i:colon])
        key = data[colon + 1 : colon + 1 + n]
        start = colon + 1 + n
        end = _skip(data, start)
        if key == b"info":
            if data[start : start + 1] != b"d":
                raise ValueError("info is not a dictionary")
            return hashlib.sha1(data[start:end]).hexdigest()
        i = end
    raise ValueError("torrent has no info dictionary")
