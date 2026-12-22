"""Consistent SQLite online backup without mutating or switching the source path."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path


def backup(source: Path, destination: Path):
    if not source.is_file():
        raise ValueError("Source journal not found")
    destination = destination.expanduser().resolve()
    destination.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
    try:
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ValueError("Backup destination must be a new file") from None
    os.close(fd)
    with (
        closing(
            sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        ) as src,
        closing(sqlite3.connect(destination)) as dst,
    ):
        src.backup(dst, pages=128)
        if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Backup integrity check failed")
        version = dst.execute("PRAGMA user_version").fetchone()[0]
        if version not in (4, 5):
            raise ValueError("Expected a v4 or v5 journal")
        active = dst.execute("""SELECT count(*) FROM execution_intents WHERE
            state NOT IN ('CLOSED','CANCELLED','REJECTED','EXPIRED')""").fetchone()[0]
    return {
        "status": "VERIFIED",
        "schema": version,
        "active_intents": active,
        "switched": False,
    }
