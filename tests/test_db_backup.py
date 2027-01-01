"""Control-plane database backup helper and CLI tests."""
from __future__ import annotations

import json
import pathlib
import sqlite3

import pytest

from app import cli
from app.config import Settings
from app.db_backup import backup_database
from app.errors import AppError, ErrorCode


def test_sqlite_backup_copies_database(tmp_path):
    source = tmp_path / "runtime.db"
    conn = sqlite3.connect(str(source))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO t (name) VALUES ('alpha')")
    conn.commit()
    conn.close()

    target = tmp_path / "backups" / "runtime-backup.db"
    result = backup_database(f"sqlite:///{source}", target)
    assert result == {"backend": "sqlite", "path": str(target)}
    assert target.exists()
    check = sqlite3.connect(str(target))
    try:
        assert check.execute("SELECT name FROM t WHERE id = 1").fetchone()[0] == "alpha"
    finally:
        check.close()


def test_backup_invalid_sqlite_errors():
    with pytest.raises(AppError) as mem:
        backup_database("sqlite:///:memory:", "/tmp/never.db")
    assert mem.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as missing:
        backup_database("sqlite:////tmp/definitely-missing-aiis.db", "/tmp/never.db")
    assert missing.value.code == ErrorCode.NOT_FOUND


def test_postgres_backup_uses_pg_dump_and_hides_failure_detail(monkeypatch, tmp_path):
    monkeypatch.setattr("app.db_backup.shutil.which", lambda _name: None)
    with pytest.raises(AppError) as no_bin:
        backup_database("postgresql+psycopg://u:p@localhost/db", tmp_path / "pg.dump")
    assert no_bin.value.code == ErrorCode.PLATFORM_OPERATION_FAILED

    monkeypatch.setattr("app.db_backup.shutil.which", lambda _name: "/usr/bin/pg_dump")

    calls = []

    class Result:
        returncode = 0
        stderr = ""
        stdout = ""

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        for arg in args:
            if str(arg).startswith("--file="):
                pathlib.Path(str(arg).split("=", 1)[1]).write_bytes(b"PGDMP fake")
        return Result()

    monkeypatch.setattr("app.db_backup.subprocess.run", fake_run)
    target = tmp_path / "pg.dump"
    result = backup_database("postgresql+psycopg://u:secret@localhost/db", target)
    assert result == {"backend": "postgresql", "path": str(target)}
    args, kwargs = calls[0]
    assert "--format=custom" in args
    assert "postgresql://u@localhost/db" in args[1]
    assert "secret" not in " ".join(args)
    assert kwargs["env"]["PGPASSWORD"] == "secret"


def test_cli_db_backup(tmp_path, monkeypatch, capsys):
    source = tmp_path / "cli.db"
    conn = sqlite3.connect(str(source))
    conn.execute("CREATE TABLE x (id INTEGER)")
    conn.commit()
    conn.close()
    settings = Settings(database_url=f"sqlite:///{source}")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    target = tmp_path / "out" / "cli-backup.db"
    assert cli.main(["db", "backup", "--output", str(target)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["backend"] == "sqlite" and target.exists()
