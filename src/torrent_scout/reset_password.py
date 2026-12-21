"""Reset the admin password from a shell:

    docker exec -it torrent-scout torrent-scout-reset-password
"""

from __future__ import annotations

import getpass
import sys

from . import config
from .auth import set_password
from .db import Database


def main() -> int:
    db = Database(config.DATA_DIR / "torrent-scout.db")
    first = getpass.getpass("New password: ")
    if getpass.getpass("Repeat: ") != first:
        print("Passwords differ.", file=sys.stderr)
        return 1
    try:
        set_password(db, first)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    print("Password changed. Existing sessions are signed out.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
