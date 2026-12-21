"""Process-level configuration from environment variables.

Settings that can be changed in the web UI live in the database (see ``db.Settings``);
the environment only provides their first value.
"""

from __future__ import annotations

import os
from pathlib import Path


def _bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
WATCH_DIR = Path(os.environ.get("WATCH_DIR", "/watch"))
# Set to true when the app is only reached over HTTPS (reverse proxy / Tailscale serve).
SECURE_COOKIES = _bool("SECURE_COOKIES", False)
# Optional: sets the admin password on first start if none is stored yet.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
# Disable the background scheduler (tests, one-off maintenance).
SCHEDULER_ENABLED = _bool("SCHEDULER_ENABLED", True)

# Editable settings and their built-in defaults. Each can be seeded from an
# environment variable of the same name in upper case (e.g. JACKETT_URL).
SETTING_DEFAULTS: dict[str, str] = {
    "jackett_url": "",
    "jackett_api_key": "",
    # Each saved search runs about once per interval, +/- jitter, at a random time.
    "interval_hours": "24",
    "jitter_hours": "4",
    # Random pause between two different searches (minutes).
    "gap_min_minutes": "3",
    "gap_max_minutes": "15",
    # Random pause between indexers when a search uses several (seconds).
    "indexer_delay_min_seconds": "10",
    "indexer_delay_max_seconds": "45",
    # Random pause between two torrent file downloads (seconds).
    "grab_delay_min_seconds": "3",
    "grab_delay_max_seconds": "12",
}


def env_default(key: str) -> str:
    return os.environ.get(key.upper(), SETTING_DEFAULTS.get(key, ""))
