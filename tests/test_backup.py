import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from kleio import backup as backend


@pytest.fixture
def source(tmp_path):
    path = tmp_path.resolve() / "kleio.db"
    db = sqlite3.connect(path)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute(
            "CREATE TABLE counts (owner TEXT, repo INTEGER, day TEXT, stars INTEGER, forks INTEGER, watchers INTEGER, PRIMARY KEY(owner,repo,day))"
        )
        db.execute("INSERT INTO counts VALUES ('fictional', 1, '2026-01-01', 4, 2, 1)")
        db.commit()
        yield path, db
    finally:
        db.close()


def test_open_wal_and_later_writes(source, tmp_path):
    path, writer = source
    assert Path(str(path) + "-wal").stat().st_size > 0
    dest = tmp_path.resolve() / "snapshot.db"
    with closing(backend.open_readonly(path)) as db:
        backend.integrity_check(db)
        backend.backup(db, dest)
    writer.execute("UPDATE counts SET stars=8")
    writer.commit()
    with closing(backend.open_readonly(dest)) as restored:
        backend.integrity_check(restored)
        assert restored.execute("SELECT stars FROM counts").fetchall() == [(4,)]
    assert writer.execute("SELECT stars FROM counts").fetchall() == [(8,)]
    assert not list(tmp_path.glob("snapshot.db-*"))


def test_existing_destination(source, tmp_path):
    _, db = source
    dest = tmp_path.resolve() / "existing.db"
    dest.write_bytes(b"keep me")
    with pytest.raises(FileExistsError):
        backend.backup(db, dest)
    assert dest.read_bytes() == b"keep me"


def test_source_collision(source):
    path, db = source
    with pytest.raises(FileExistsError):
        backend.backup(db, path)
    backend.integrity_check(db)


@pytest.mark.parametrize("dangling", [False, True])
def test_symlink_destination(source, tmp_path, dangling):
    _, db = source
    target = tmp_path.resolve() / "target"
    if not dangling:
        target.write_bytes(b"untouched")
    link = tmp_path.resolve() / "alias.db"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("Symlinks unavailable on this host")
    with pytest.raises(FileExistsError):
        backend.backup(db, link)
    assert link.is_symlink()
    if dangling:
        assert not target.exists()
    else:
        assert target.read_bytes() == b"untouched"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_permissions(source, tmp_path):
    _, db = source
    dest = tmp_path.resolve() / "private.db"
    backend.backup(db, dest)
    assert dest.stat().st_mode & 0o777 == 0o600


def test_failed_check_cleanup(source, tmp_path, monkeypatch):
    _, db = source
    dest = tmp_path.resolve() / "failed.db"

    def fail(_db):
        raise RuntimeError("injected failure")

    monkeypatch.setattr(backend, "integrity_check", fail)
    with pytest.raises(RuntimeError, match="injected failure"):
        backend.backup(db, dest)
    assert not dest.exists()
    assert not list(tmp_path.glob(".kleio-backup-*"))


def test_concurrent_destination_collision(source, tmp_path, monkeypatch):
    _, db = source
    dest = tmp_path.resolve() / "collision.db"
    real_link = os.link

    def collide(src, dst):
        Path(dst).write_bytes(b"racing file")
        real_link(src, dst)

    monkeypatch.setattr(backend.os, "link", collide)
    with pytest.raises(FileExistsError):
        backend.backup(db, dest)
    assert dest.read_bytes() == b"racing file"
    assert not list(tmp_path.glob(".kleio-backup-*"))


def test_missing_source(tmp_path):
    path = tmp_path.resolve() / "missing.db"
    with pytest.raises(FileNotFoundError):
        backend.open_readonly(path)
    assert not path.exists()


def test_corrupt_database(tmp_path):
    path = tmp_path.resolve() / "corrupt.db"
    path.write_bytes(b"not a database")
    with closing(backend.open_readonly(path)) as db:
        with pytest.raises(sqlite3.DatabaseError):
            backend.integrity_check(db)


def test_uncommitted_source_transaction(source, tmp_path):
    _, db = source
    db.execute("UPDATE counts SET stars=99")
    with pytest.raises(RuntimeError, match="Finish the source transaction"):
        backend.backup(db, tmp_path.resolve() / "uncommitted.db")
    db.rollback()


def test_symlink_directory(source, tmp_path):
    _, db = source
    target = tmp_path.resolve() / "real"
    target.mkdir()
    alias = tmp_path.resolve() / "alias"
    try:
        alias.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks unavailable on this host")
    with pytest.raises(RuntimeError, match="non-symlink"):
        backend.backup(db, alias / "backup.db")
    assert not list(target.iterdir())


def test_source_symlink(source, tmp_path):
    path, _ = source
    alias = tmp_path.resolve() / "source-link.db"
    try:
        alias.symlink_to(path)
    except OSError:
        pytest.skip("Symlinks unavailable on this host")
    with pytest.raises(RuntimeError, match="regular database"):
        backend.open_readonly(alias)


def test_missing_destination_parent(source, tmp_path):
    _, db = source
    parent = tmp_path.resolve() / "absent"
    with pytest.raises(RuntimeError, match="existing"):
        backend.backup(db, parent / "backup.db")
    assert not parent.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX source ownership policy")
def test_hardlinked_source(source, tmp_path):
    path, _ = source
    alias = tmp_path.resolve() / "hardlink.db"
    os.link(path, alias)
    with pytest.raises(RuntimeError, match="owned"):
        backend.open_readonly(alias)


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_existing_destination_sidecar(source, tmp_path, suffix):
    _, db = source
    dest = tmp_path.resolve() / "snapshot.db"
    sidecar = Path(str(dest) + suffix)
    sidecar.write_bytes(b"keep existing sidecar")
    with pytest.raises(FileExistsError, match="sidecar"):
        backend.backup(db, dest)
    assert not dest.exists()
    assert sidecar.read_bytes() == b"keep existing sidecar"
