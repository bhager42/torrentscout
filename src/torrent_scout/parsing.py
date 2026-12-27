"""Release-name parsing, query matching and quality ranking.

Every release gets *identity keys* describing what it contains, so the same
episode/movie is never grabbed twice even when a different release group or
indexer offers it:

    ep:<title>:<season>:<episode>    one episode ("a" = absolute numbering, e.g. anime)
    season:<title>:<season>          a season pack
    date:<title>:<yyyy-mm-dd>        a daily show
    movie:<title>:<year>             a movie (the year may be empty)
    other:<normalized name>          anything else Jackett returns

An episode or season whose release names the show's year has it in the title
part: ``ep:battlestar galactica@2003:1:1``. A key without a year stands for any
year (see ``split_year`` and ``selector.Owned``).
"""

from __future__ import annotations

import re
import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from typing import Any

from guessit import guessit

RESOLUTION_SCORE = {
    "4320p": 500, "2160p": 400, "1440p": 350, "1080p": 300, "1080i": 290,
    "720p": 200, "576p": 110, "540p": 105, "480p": 100, "360p": 50,
}
RESOLUTION_CHOICES = ("2160p", "1080p", "720p", "480p")

# Theatre recordings are never "best quality".
BLOCKED_SOURCES = {
    "camera", "hd camera", "telesync", "hd telesync", "telecine", "hd telecine",
    "workprint", "screener",
}

_QUALITY_TOKEN = re.compile(r"(?<![a-z0-9])(4320p|2160p|4k|uhd|1440p|1080p|1080i|720p|576p|480p)(?![a-z0-9])", re.I)
_SEASON_EP = re.compile(r"(?<![a-z0-9])s(\d{1,3})(?:\s*e(\d{1,4}))?(?![a-z0-9])", re.I)
_SEASON_WORD = re.compile(r"(?<![a-z0-9])season\s+(\d{1,3})(?![a-z0-9])", re.I)
# Words that may follow the title in a release name without making it a different title.
_TAIL_START = re.compile(
    r"^(?:(?:19|20)\d{2}|s\d{1,3}|e\d{1,4}|\d{1,4}p|\d{3,4}i|4k|uhd|complete|season|series|"
    r"ep|episode|web|webrip|webdl|hdtv|bluray|bdrip|brrip|dvdrip|remux|"
    r"proper|repack|extended|uncut|unrated|directors|remastered|multi|dual|x264|x265|h264|h265|hevc|"
    r"avc|imax|hdr|dv|internal|limited|batch|flac|mp3|epub|pdf)$"
)


# Letters that release names spell in ASCII but Unicode does not decompose.
_LATIN = str.maketrans({"ø": "o", "ł": "l", "æ": "ae", "œ": "oe", "đ": "d", "ð": "d", "þ": "th"})
_VOICED_MARKS = "\u3099\u309a"  # turn one Japanese letter into another; not accents


def normalize(text: str) -> str:
    """Lowercase, strip accents and punctuation: 'Shōgun (2024)' -> 'shogun 2024'.

    Letters of every script are kept: 'Дюна.2021' -> 'дюна 2021'.
    """
    text = unicodedata.normalize("NFKD", text).casefold()
    text = "".join(c for c in text if c in _VOICED_MARKS or not unicodedata.combining(c))
    text = unicodedata.normalize("NFC", text).translate(_LATIN).replace("&", " and ")
    text = re.sub(r"['’`]", "", text)
    text = re.sub(r"[\W_]+", " ", text)
    return text.strip()


def split_year(key: str) -> tuple[str, str | None]:
    """An identity key without its year, and the year: 'movie:dune:2021' -> ('movie:dune:', '2021')."""
    if key.startswith("movie:"):
        base, _, year = key.rpartition(":")
        return f"{base}:", year or None
    if key.startswith(("ep:", "season:")) and (m := re.search(r"@(\d{4})(?=:)", key)):
        return key[: m.start()] + key[m.end() :], m.group(1)
    return key, None


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    return str(value)


# ---------------------------------------------------------------------------
# Query


@dataclass(slots=True)
class QuerySpec:
    raw: str
    search_text: str          # what is sent to Jackett
    title: str                # normalized title words used for matching
    tokens: list[str]
    seasons: list[int]
    episode: int | None
    resolution: str | None
    base_text: str = ""       # search text without the quality, e.g. "The Bear"

    def season_text(self, season: int) -> str:
        """Search text for one season: 'The Bear S03 2160p'."""
        return " ".join(p for p in (self.base_text, f"S{season:02d}", self.resolution) if p)


def parse_query(query: str, resolution: str | None = None) -> QuerySpec:
    """Split a user query such as 'The Bear S03 2160p' into title, season and quality.

    The quality is both a filter and part of the text sent to Jackett, so an
    indexer's limited result pages (80 on 1337x) are spent on the wanted quality.
    "4K"/"UHD" are sent as "2160p", which is how nearly all releases are named.
    A quality chosen in the form (``resolution``) replaces one typed in the query.
    """
    text = query.strip()
    found_res = None
    if m := _QUALITY_TOKEN.search(text):
        token = m.group(1).lower()
        found_res = "2160p" if token in {"4k", "uhd"} else token
        text = _QUALITY_TOKEN.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()

    seasons: list[int] = []
    episode: int | None = None
    title_text = text
    if m := _SEASON_EP.search(text):
        seasons = [int(m.group(1))]
        episode = int(m.group(2)) if m.group(2) else None
        title_text = _SEASON_EP.sub(" ", title_text)
    elif m := _SEASON_WORD.search(text):
        seasons = [int(m.group(1))]
        title_text = _SEASON_WORD.sub(" ", title_text)

    title = normalize(title_text)
    effective = resolution or found_res
    base = text or (query.strip() if not found_res else "")
    return QuerySpec(
        raw=query,
        search_text=" ".join(p for p in (base, effective) if p) or query.strip(),
        title=title,
        tokens=title.split(),
        seasons=seasons,
        episode=episode,
        resolution=effective,
        base_text=base,
    )


# ---------------------------------------------------------------------------
# Releases


@dataclass(slots=True)
class Release:
    name: str
    norm_name: str
    title: str                # normalized
    year: int | None
    kind: str                 # episode | season | daily | movie | other
    seasons: list[int] = field(default_factory=list)
    episodes: list[int] = field(default_factory=list)
    air_date: date | None = None
    resolution: str | None = None
    source: str | None = None
    other: list[str] = field(default_factory=list)
    video_codec: str | None = None
    group: str | None = None
    proper: int = 0
    video_like: bool = False

    @property
    def show_year(self) -> int | None:
        """The year that tells two shows with one title apart ('Show.2003.S01E01').

        A year elsewhere in the name ('Show.S05E01.2023') is when the episode aired.
        """
        if self.year and f" {self.title} {self.year} " in f" {self.norm_name} ":
            return self.year
        return None

    @property
    def keys(self) -> list[str]:
        t = self.title
        if self.kind in ("episode", "season") and self.show_year:
            t = f"{t}@{self.show_year}"
        match self.kind:
            case "episode":
                season = str(self.seasons[0]) if self.seasons else "a"
                return [f"ep:{t}:{season}:{e}" for e in self.episodes]
            case "season":
                return [f"season:{t}:{s}" for s in self.seasons]
            case "daily":
                return [f"date:{t}:{self.air_date.isoformat() if self.air_date else ''}"]
            case "movie":
                return [f"movie:{t}:{self.year or ''}"]
            case _:
                return [f"other:{normalize(_QUALITY_TOKEN.sub(' ', self.name))}"]

    @property
    def blocked_source(self) -> bool:
        return (self.source or "").lower() in BLOCKED_SOURCES

    @property
    def quality_label(self) -> str:
        parts = [self.resolution or ""]
        src = self.source or ""
        if "Remux" in self.other:
            src = f"{src} Remux".strip()
        elif "Rip" in self.other and src:
            src = f"{src}Rip"
        parts.append(src)
        if self.video_codec:
            parts.append(self.video_codec)
        if self.proper:
            parts.append("Proper" if self.proper == 1 else f"Proper x{self.proper}")
        return " ".join(p for p in parts if p) or "unknown"

    @property
    def resolution_score(self) -> int:
        return RESOLUTION_SCORE.get(self.resolution or "", 0)

    @property
    def source_score(self) -> int:
        src = (self.source or "").lower()
        rip = "Rip" in self.other
        if "Remux" in self.other:
            return 60
        if src in {"ultra hd blu-ray", "blu-ray"}:
            return 42 if rip else 50
        if src == "web":
            return 40 if rip else 45
        if src in {"hdtv", "ultra hdtv"}:
            return 20
        if src in {"dvd", "hd-dvd"}:
            return 15
        if src in {"tv", "digital tv", "satellite"}:
            return 10
        if src in BLOCKED_SOURCES:
            return -100
        return 30  # unknown source: middle of the road


_guess_lock = threading.Lock()  # a run and a preview may parse in two threads; guessit has global state


@lru_cache(maxsize=4096)
def _guess(name: str) -> dict:
    try:
        with _guess_lock:
            return dict(guessit(name))
    except Exception:  # guessit can choke on odd names; treat as unparsed
        return {}


def parse_release(name: str) -> Release:
    g = _guess(name)
    title = normalize(_as_text(g.get("title")))
    seasons = [s for s in _as_list(g.get("season")) if isinstance(s, int)]
    episodes = [e for e in _as_list(g.get("episode")) if isinstance(e, int)]
    air_date = g.get("date") if isinstance(g.get("date"), date) else None
    year = g.get("year") if isinstance(g.get("year"), int) else None
    resolution = g.get("screen_size") if isinstance(g.get("screen_size"), str) else None
    source = _as_text(g.get("source")) or None
    other = [str(o) for o in _as_list(g.get("other"))]
    video_like = bool(resolution or source or g.get("video_codec") or seasons or episodes or air_date)
    # guessit keeps "Part Two" etc. outside the title; put it back so
    # 'Dune Part Two' and 'Dune' are different titles.
    if g.get("part") is not None and g.get("type") == "movie":
        title = f"{title} part {g['part']}".strip()

    kind = "other"
    if g.get("type") == "episode":
        if air_date and not episodes:
            kind = "daily"
        elif episodes:
            kind = "episode"
        elif seasons:
            kind = "season"
    elif g.get("type") == "movie" and video_like and title:
        kind = "movie"
    if not title:
        kind = "other"

    return Release(
        name=name,
        norm_name=normalize(name),
        title=title,
        year=year,
        kind=kind,
        seasons=seasons,
        episodes=episodes,
        air_date=air_date,
        resolution=resolution,
        source=source,
        other=other,
        video_codec=_as_text(g.get("video_codec")) or None,
        group=_as_text(g.get("release_group")) or None,
        proper=int(g.get("proper_count") or 0),
        video_like=video_like,
    )


_PART_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "i": "1", "ii": "2", "iii": "3"}


def _part_normalized(title: str) -> str:
    """'dune part two' -> 'dune part 2' so query and release forms agree."""
    words = title.split()
    for i, w in enumerate(words[:-1]):
        if w == "part" and words[i + 1] in _PART_WORDS:
            words[i + 1] = _PART_WORDS[words[i + 1]]
    return " ".join(words)


def title_matches(spec: QuerySpec, rel: Release, strict: bool = True) -> bool:
    """Does this release belong to the query's title?

    Strict matching (default) requires the parsed title to equal the query, so
    'The Bear' does not match 'The Bear Grylls Show'. Non-video results (music,
    books, software) fall back to "all query words present".
    """
    if not spec.tokens:
        return False
    q = _part_normalized(spec.title)
    variants = {_part_normalized(rel.title)}
    if rel.year:
        variants.add(_part_normalized(f"{rel.title} {rel.year}"))
    if q in variants:
        return True

    # The release name starts with the query, followed only by release "noise"
    # (year, SxxEyy, quality...). Catches titles guessit splits oddly.
    name = _part_normalized(rel.norm_name)
    if name == q:
        return True
    if name.startswith(q + " "):
        next_word = name[len(q) + 1 :].split(" ", 1)[0]
        if _TAIL_START.match(next_word):
            return True

    if strict and rel.video_like:
        return False
    words = set(rel.norm_name.split())
    return all(tok in words for tok in spec.tokens)


def season_episode_matches(spec: QuerySpec, rel: Release) -> bool:
    if not spec.seasons:
        return True
    if not set(spec.seasons) & set(rel.seasons):
        return False
    if spec.episode is not None:
        return rel.kind == "episode" and spec.episode in rel.episodes
    return True


def term_list(text: str) -> list[str]:
    return [t.strip() for t in text.split(",") if t.strip()]


def term_matches(term: str, name: str) -> bool:
    """A term is a case-insensitive phrase, or a regex written as /.../."""
    if len(term) > 2 and term.startswith("/") and term.endswith("/"):
        try:
            return re.search(term[1:-1], name, re.I) is not None
        except re.error:
            return False
    needle = normalize(term)
    return bool(needle) and f" {needle} " in f" {normalize(name)} "
