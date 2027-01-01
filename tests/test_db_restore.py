"""Control-plane DB restore, backup listing and CLI tests."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

import pytest

from app import cli
from app.config import Settings
from app.db_backup import (
    backup_database, list_backups, restore_database, verify_database_backup,
)
from app.errors import AppError, ErrorCode


def _make_db(path, value="alpha"):
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO t (name) VALUES (?)", (value,))
    conn.commit()
    conn.close()


def _read_names(path):
    conn = sqlite3.connect(str(path))
    try:
        return [row[0] for row in conn.execute("SELECT name FROM t ORDER BY id")]
    finally:
        conn.close()


def _make_backup(tmp_path, value="alpha"):
    source = tmp_path / "source.db"
    _make_db(source, value)
    backup = tmp_path / "runtime-backup.db"
    backup_database(f"sqlite:///{source}", backup)
    return backup


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _patch_pg_restore(monkeypatch, *, restore_returncode=0, restore_stderr="",
                      table_count=0, psql_returncode=0):
    calls = []
    monkeypatch.setattr("app.db_backup.shutil.which", lambda name: f"/usr/bin/{name}")

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        if args and args[0] == "psql":
            return _Proc(psql_returncode, stdout=f"{table_count}\n")
        if "--list" in args:
            return _Proc(0, stdout="1; 0 0 TABLE public t postgres\n")
        return _Proc(restore_returncode, stderr=restore_stderr)

    monkeypatch.setattr("app.db_backup.subprocess.run", fake_run)
    return calls


def _make_pg_dump(tmp_path, name="runtime-pg.dump"):
    dump = tmp_path / name
    dump.write_bytes(b"PGDMP fake archive")
    return dump


# --- SQLite restore ---

def test_sqlite_restore_to_new_path(tmp_path):
    backup = _make_backup(tmp_path)
    target = tmp_path / "restore" / "target.db"
    result = restore_database(backup, f"sqlite:///{target}", confirm_restore=True)
    assert result == {"backend": "sqlite", "target": str(target), "restored": True}
    assert _read_names(target) == ["alpha"]
    assert verify_database_backup(target)["valid"] is True
    assert not list(target.parent.glob("*.restore-tmp"))


def test_sqlite_restore_requires_confirm(tmp_path):
    backup = _make_backup(tmp_path)
    target = tmp_path / "target.db"
    with pytest.raises(AppError) as exc:
        restore_database(backup, f"sqlite:///{target}")
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert not target.exists()


def test_sqlite_restore_refuses_nonempty_target_and_allows_overwrite(tmp_path):
    backup = _make_backup(tmp_path, "alpha")
    target = tmp_path / "target.db"
    _make_db(target, "old")

    with pytest.raises(AppError) as exc:
        restore_database(backup, f"sqlite:///{target}", confirm_restore=True)
    assert exc.value.code == ErrorCode.CONFLICT
    assert exc.value.status_code == 409
    assert _read_names(target) == ["old"]

    result = restore_database(
        backup, f"sqlite:///{target}", confirm_restore=True, allow_overwrite=True,
    )
    assert result["restored"] is True
    assert _read_names(target) == ["alpha"]


def test_sqlite_restore_rejects_invalid_target_urls(tmp_path):
    backup = _make_backup(tmp_path)
    for url in ("sqlite:///:memory:", "sqlite:///"):
        with pytest.raises(AppError) as exc:
            restore_database(backup, url, confirm_restore=True)
        assert exc.value.code == ErrorCode.VALIDATION_ERROR

    with pytest.raises(AppError) as same:
        restore_database(backup, f"sqlite:///{backup}", confirm_restore=True)
    assert same.value.code == ErrorCode.VALIDATION_ERROR
    assert _read_names(backup) == ["alpha"]


def test_restore_rejects_bad_inputs(tmp_path):
    target = tmp_path / "target.db"
    with pytest.raises(AppError) as missing:
        restore_database(tmp_path / "missing.db", f"sqlite:///{target}", confirm_restore=True)
    assert missing.value.code == ErrorCode.NOT_FOUND

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"definitely not a sqlite database")
    with pytest.raises(AppError) as bad:
        restore_database(corrupt, f"sqlite:///{target}", confirm_restore=True)
    assert bad.value.code == ErrorCode.VALIDATION_ERROR

    backup = _make_backup(tmp_path)
    with pytest.raises(AppError) as mismatch:
        restore_database(
            backup, "postgresql+psycopg://u:p@localhost/db", confirm_restore=True,
        )
    assert mismatch.value.code == ErrorCode.VALIDATION_ERROR
    assert not target.exists()


def test_restore_rejects_unsupported_backend_and_bad_url(tmp_path):
    backup = _make_backup(tmp_path)
    with pytest.raises(AppError) as unsupported:
        restore_database(backup, "mysql://u:p@localhost/db", confirm_restore=True)
    assert unsupported.value.code == ErrorCode.VALIDATION_ERROR
    with pytest.raises(AppError) as bad_url:
        restore_database(backup, "not a url", confirm_restore=True)
    assert bad_url.value.code == ErrorCode.VALIDATION_ERROR


# --- PostgreSQL restore ---

def test_postgres_restore_without_pg_restore_errors(tmp_path, monkeypatch):
    dump = _make_pg_dump(tmp_path)
    monkeypatch.setattr("app.db_backup.shutil.which", lambda name: None)
    with pytest.raises(AppError) as exc:
        restore_database(
            dump, "postgresql+psycopg://u:secret@localhost/db", confirm_restore=True,
        )
    assert exc.value.code == ErrorCode.PLATFORM_OPERATION_FAILED
    assert "pg_restore" in exc.value.message


def test_postgres_restore_passes_args_and_password_env(tmp_path, monkeypatch):
    dump = _make_pg_dump(tmp_path)
    calls = _patch_pg_restore(monkeypatch)
    result = restore_database(
        dump, "postgresql+psycopg://ops:sup3r-secret@localhost:5432/appdb",
        confirm_restore=True,
    )
    assert result["backend"] == "postgresql"
    assert result["restored"] is True
    assert "sup3r-secret" not in json.dumps(result)

    restore_calls = [(args, kwargs) for args, kwargs in calls if "--list" not in args]
    assert len(restore_calls) == 2
    psql_args, psql_kwargs = restore_calls[0]
    assert psql_args[0] == "psql"
    assert "--dbname=postgresql://ops@localhost:5432/appdb" in psql_args
    assert "sup3r-secret" not in " ".join(psql_args)
    assert psql_kwargs["env"]["PGPASSWORD"] == "sup3r-secret"
    args, kwargs = restore_calls[1]
    assert args[:4] == ["pg_restore", "--clean", "--if-exists", "--no-owner"]
    assert "--single-transaction" in args and "--exit-on-error" in args
    assert "--dbname=postgresql://ops@localhost:5432/appdb" in args
    assert args[-1] == str(dump)
    assert "sup3r-secret" not in " ".join(args)
    assert kwargs["env"]["PGPASSWORD"] == "sup3r-secret"
    assert kwargs["env"] is not None


def test_postgres_restore_refuses_nonempty_target_and_allows_overwrite(tmp_path, monkeypatch):
    dump = _make_pg_dump(tmp_path)
    calls = _patch_pg_restore(monkeypatch, table_count=3)
    with pytest.raises(AppError) as exc:
        restore_database(
            dump, "postgresql+psycopg://ops:sup3r-secret@localhost:5432/appdb",
            confirm_restore=True,
        )
    assert exc.value.code == ErrorCode.CONFLICT
    assert exc.value.status_code == 409
    assert not [c for c in calls if c[0] and c[0][0] == "pg_restore" and "--list" not in c[0]]

    calls = _patch_pg_restore(monkeypatch, table_count=3)
    result = restore_database(
        dump, "postgresql+psycopg://ops:sup3r-secret@localhost:5432/appdb",
        confirm_restore=True, allow_overwrite=True,
    )
    assert result["restored"] is True
    assert any(c[0][0] == "pg_restore" and "--single-transaction" in c[0] for c in calls)


def test_postgres_restore_failure_does_not_leak_password(tmp_path, monkeypatch):
    dump = _make_pg_dump(tmp_path)
    _patch_pg_restore(
        monkeypatch, restore_returncode=1,
        restore_stderr="pg_restore: error: connection to postgresql://ops:sup3r-secret@localhost failed",
    )
    with pytest.raises(AppError) as exc:
        restore_database(
            dump, "postgresql+psycopg://ops:sup3r-secret@localhost:5432/appdb",
            confirm_restore=True,
        )
    assert exc.value.code == ErrorCode.PLATFORM_OPERATION_FAILED
    payload = json.dumps({"message": exc.value.message, "details": exc.value.details})
    assert "sup3r-secret" not in payload


def test_postgres_restore_requires_database_name(tmp_path, monkeypatch):
    dump = _make_pg_dump(tmp_path)
    _patch_pg_restore(monkeypatch)
    with pytest.raises(AppError) as exc:
        restore_database(dump, "postgresql://u:p@localhost", confirm_restore=True)
    assert exc.value.code == ErrorCode.VALIDATION_ERROR


# --- list_backups ---

def test_list_backups_missing_dir_errors(tmp_path):
    with pytest.raises(AppError) as exc:
        list_backups(tmp_path / "missing")
    assert exc.value.code == ErrorCode.NOT_FOUND


def test_list_backups_filters_sorts_and_verifies(tmp_path, monkeypatch):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    good = backup_dir / "runtime-20260101T000000000000Z.db"
    _make_db(good, "alpha")
    dump = backup_dir / "runtime-20260102T000000000000Z.dump"
    dump.write_bytes(b"PGDMP fake archive")
    corrupt = backup_dir / "runtime-20260103T000000000000Z.db"
    corrupt.write_bytes(b"not a database")
    (backup_dir / "other.db").write_bytes(b"ignored")
    (backup_dir / "runtime-notes.txt").write_bytes(b"ignored")
    (backup_dir / "runtime-20260104T000000000000Z.db").mkdir()

    listed = list_backups(backup_dir)
    assert [entry["filename"] for entry in listed] == [corrupt.name, dump.name, good.name]
    assert [entry["backend"] for entry in listed] == ["sqlite", "postgresql", "sqlite"]
    assert listed[2]["path"] == str(good)
    assert listed[2]["size"] == good.stat().st_size
    assert datetime.fromisoformat(listed[2]["mtime"])
    assert all("valid" not in entry for entry in listed)

    _patch_pg_restore(monkeypatch)
    verified = list_backups(backup_dir, verify=True)
    by_name = {entry["filename"]: entry for entry in verified}
    assert by_name[corrupt.name]["valid"] is False
    assert by_name[corrupt.name]["error"]
    assert by_name[dump.name]["valid"] is True
    assert by_name[good.name]["valid"] is True


def test_list_backups_empty_dir_returns_empty(tmp_path):
    backup_dir = tmp_path / "empty"
    backup_dir.mkdir()
    assert list_backups(backup_dir) == []


# --- CLI ---

def _patch_cli_settings(monkeypatch, tmp_path):
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'unused.db'}")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)


def test_cli_db_backups_success_and_missing_dir(tmp_path, monkeypatch, capsys):
    _patch_cli_settings(monkeypatch, tmp_path)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    _make_db(backup_dir / "runtime-20260101T000000000000Z.db", "alpha")

    assert cli.main(["db", "backups", "--dir", str(backup_dir), "--verify"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["filename"] == "runtime-20260101T000000000000Z.db"
    assert payload[0]["valid"] is True

    assert cli.main(["db", "backups", "--dir", str(tmp_path / "missing")]) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == ErrorCode.NOT_FOUND


def test_cli_db_restore_success_and_confirmation_guard(tmp_path, monkeypatch, capsys):
    _patch_cli_settings(monkeypatch, tmp_path)
    backup = _make_backup(tmp_path)
    target = tmp_path / "cli-target.db"

    assert cli.main([
        "db", "restore", "--input", str(backup), "--target-url", f"sqlite:///{target}",
    ]) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == ErrorCode.VALIDATION_ERROR
    assert not target.exists()

    assert cli.main([
        "db", "restore", "--input", str(backup),
        "--target-url", f"sqlite:///{target}", "--confirm-restore",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"backend": "sqlite", "target": str(target), "restored": True}
    assert _read_names(target) == ["alpha"]


def test_cli_db_restore_overwrite_flag(tmp_path, monkeypatch, capsys):
    _patch_cli_settings(monkeypatch, tmp_path)
    backup = _make_backup(tmp_path, "alpha")
    target = tmp_path / "cli-existing.db"
    _make_db(target, "old")

    base = [
        "db", "restore", "--input", str(backup),
        "--target-url", f"sqlite:///{target}", "--confirm-restore",
    ]
    assert cli.main(base) == 1
    assert json.loads(capsys.readouterr().err)["code"] == ErrorCode.CONFLICT
    assert _read_names(target) == ["old"]

    assert cli.main(base + ["--allow-overwrite"]) == 0
    assert json.loads(capsys.readouterr().out)["restored"] is True
    assert _read_names(target) == ["alpha"]
