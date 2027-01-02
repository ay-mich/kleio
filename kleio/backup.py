"""Offline history backups for an existing, private SQLite database."""

import os
import sqlite3
import stat
import tempfile
import time
from pathlib import Path


def open_readonly(path: str | os.PathLike[str]) -> sqlite3.Connection:
    resolved = Path(path).absolute()
    info = resolved.lstat()
    if not stat.S_ISREG(info.st_mode) or resolved.is_symlink():
        raise RuntimeError("History requires an existing regular database file.")
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_nlink != 1):
        raise RuntimeError("History requires a regular file owned by this user.")
    db = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=15)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
    except BaseException:
        db.close()
        raise
    return db


def integrity_check(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise RuntimeError("SQLite quick_check failed.")


def backup(db: sqlite3.Connection, destination: str | os.PathLike[str]) -> None:
    """Publish a checked snapshot without replacing an existing destination.

    The destination directory must already exist, be trusted and remain stable.
    A filesystem supporting hard links is required for no-clobber publication.
    This is not a multi-file backup or a power-loss durability guarantee.
    """
    if db.in_transaction:
        raise RuntimeError("Finish the source transaction before backing up.")
    destination = Path(os.path.abspath(destination))
    parent = destination.parent
    if not parent.is_dir() or parent.resolve() != parent:
        raise RuntimeError("Use an existing, non-symlink destination directory.")
    if any(
        os.path.lexists(str(destination) + suffix)
        for suffix in ("", "-wal", "-shm", "-journal")
    ):
        raise FileExistsError("Backup destination or SQLite sidecar already exists.")
    fd, name = tempfile.mkstemp(prefix=".kleio-backup-", suffix=".db", dir=parent)
    temporary = Path(name)
    try:
        os.close(fd)
        if os.name == "posix":
            temporary.chmod(0o600)
        target = sqlite3.connect(temporary, timeout=15)
        try:
            target.execute("PRAGMA trusted_schema=OFF")
            deadline = time.monotonic() + 30

            def progress(status: int, remaining: int, total: int) -> None:
                if status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
                    raise TimeoutError("SQLite backup exceeded its time budget.")

            db.backup(target, pages=128, progress=progress, sleep=0.05)
            if target.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise RuntimeError("Backup must be a self-contained database.")
            integrity_check(target)
        finally:
            target.close()
        if any(Path(name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise RuntimeError("Unexpected backup sidecar.")
        with temporary.open("r+b") as stream:
            os.fsync(stream.fileno())
        # A concurrent file or symlink at destination causes EEXIST, not replacement.
        os.link(temporary, destination)
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(name + suffix).unlink(missing_ok=True)
