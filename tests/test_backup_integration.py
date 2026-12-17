import sqlite3
from contextlib import closing

from typer.testing import CliRunner

from kleio import cli, github, history


def test_cli_backup_and_check(tmp_path, monkeypatch):
    home = tmp_path.resolve() / "private"
    monkeypatch.setenv("KLEIO_HOME", str(home))

    def no_network(*args, **kwargs):
        raise AssertionError("Backup must not contact GitHub")

    monkeypatch.setattr(github, "connect", no_network)
    source = home / "kleio.db"
    destination = tmp_path.resolve() / "snapshot.db"
    runner = CliRunner()
    with closing(history.database(source)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("INSERT INTO counts VALUES ('fictional', 1, '2026-01-01', 4, 2, 1)")
        db.commit()
        result = runner.invoke(cli.app, ["--backup", str(destination)])
        assert result.exit_code == 0, result.output
        result = runner.invoke(cli.app, ["--integrity-check"])
        assert result.exit_code == 0, result.output
        with closing(sqlite3.connect(destination)) as copied:
            assert copied.execute("SELECT stars FROM counts").fetchall() == [(4,)]
            history.integrity_check(copied)
        original = destination.read_bytes()
        result = runner.invoke(cli.app, ["--backup", str(destination)])
        assert result.exit_code == 1, result.output
        assert destination.read_bytes() == original


def test_cli_missing_source_is_not_created(tmp_path, monkeypatch):
    home = tmp_path / "missing"
    monkeypatch.setenv("KLEIO_HOME", str(home))
    result = CliRunner().invoke(cli.app, ["--integrity-check"])
    assert result.exit_code == 1, result.output
    assert not home.exists()


def test_cli_rejects_other_operations(tmp_path, monkeypatch):
    home = tmp_path / "missing"
    monkeypatch.setenv("KLEIO_HOME", str(home))
    runner = CliRunner()
    for args in [
        ["--backup", str(tmp_path / "out.db"), "--sync"],
        ["--integrity-check", "--refresh"],
        ["--integrity-check", "--backup", str(tmp_path / "out.db")],
    ]:
        result = runner.invoke(cli.app, args)
        assert result.exit_code == 1, result.output
    assert not home.exists()
