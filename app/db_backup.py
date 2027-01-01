"""Control-plane database backup helper (SQLite online backup / PostgreSQL pg_dump)."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.engine import URL, make_url

from app import obs_metrics
from app.errors import AppError, ErrorCode
from app import i18n as _i18n

_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@")


def _sanitize_stderr(text: Any) -> str:
    """Mask credentials in tool stderr and keep only the tail."""
    cleaned = _URL_CRED_RE.sub(r"\1***@", str(text or "")).strip()
    return cleaned[-500:]


def backup_database(database_url: str, output_path: str | Path) -> dict[str, str]:
    """Create a control-plane database backup at ``output_path``."""
    if not str(database_url or "").strip():
        raise AppError(ErrorCode.VALIDATION_ERROR, "DATABASE_URL 未配置", 422)
    url = make_url(str(database_url))
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    backend = url.get_backend_name()
    if backend == "sqlite":
        source = url.database
        if not source or source == ":memory:":
            raise AppError(ErrorCode.VALIDATION_ERROR, "SQLite 内存库无法备份", 422)
        source_path = Path(source)
        if not source_path.exists():
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('SQLite 数据库文件不存在: {0}', source_path), 404)
        tmp = target.with_name(f".{target.name}.tmp")
        tmp.unlink(missing_ok=True)
        src = sqlite3.connect(str(source_path))
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)
        except sqlite3.Error as exc:
            dst.close()
            src.close()
            tmp.unlink(missing_ok=True)
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, _i18n.L('SQLite 备份失败: {0}', exc), 500) from exc
        dst.close()
        src.close()
        os.replace(tmp, target)
        return {"backend": "sqlite", "path": str(target)}
    if backend == "postgresql":
        if shutil.which("pg_dump") is None:
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, "pg_dump 未安装，无法备份 PostgreSQL", 500)
        dsn = URL.create(
            drivername="postgresql", username=url.username, password=None,
            host=url.host, port=url.port, database=url.database, query=url.query,
        ).render_as_string(hide_password=False)
        env = os.environ.copy()
        if url.password is not None:
            env["PGPASSWORD"] = str(url.password)
        tmp = target.with_name(f".{target.name}.tmp")
        tmp.unlink(missing_ok=True)
        proc = subprocess.run(
            ["pg_dump", f"--dbname={dsn}", "--format=custom", f"--file={tmp}"],
            capture_output=True, text=True, check=False, env=env,
        )
        if proc.returncode != 0:
            tmp.unlink(missing_ok=True)
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            message = detail[-1] if detail else f"pg_dump exited {proc.returncode}"
            raise AppError(
                ErrorCode.PLATFORM_OPERATION_FAILED,
                _i18n.L('PostgreSQL 备份失败: {0}', message), 500,
            )
        os.replace(tmp, target)
        return {"backend": "postgresql", "path": str(target)}
    raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的数据库后端: {0}', backend), 422)


def backup_control_plane(database_url: str, backup_dir: str | Path, *,
                         retention_days: int = 30, now: datetime | None = None) -> dict[str, Any]:
    """Write a timestamped control-plane backup and prune expired files."""
    started = time.monotonic()
    try:
        when = now or datetime.now(timezone.utc)
        directory = Path(backup_dir)
        directory.mkdir(parents=True, exist_ok=True)
        backend = make_url(str(database_url)).get_backend_name()
        suffix = ".db" if backend == "sqlite" else ".dump"
        target = directory / f"runtime-{when.strftime('%Y%m%dT%H%M%S%fZ')}{suffix}"
        backup_database(database_url, target)
        pruned: list[str] = []
        if int(retention_days or 0) > 0:
            cutoff = when - timedelta(days=int(retention_days))
            for item in sorted(directory.glob("runtime-*")):
                if item == target or not item.is_file():
                    continue
                mtime = datetime.fromtimestamp(item.stat().st_mtime, tz=timezone.utc)
                if mtime < cutoff:
                    item.unlink(missing_ok=True)
                    pruned.append(str(item))
        size_bytes = 0
        try:
            size_bytes = target.stat().st_size
        except OSError:
            pass
    except Exception:
        obs_metrics.record_backup_control_plane(False, time.monotonic() - started)
        raise
    obs_metrics.record_backup_control_plane(
        True, time.monotonic() - started, size_bytes, timestamp=when.timestamp(),
    )
    return {"backend": backend, "path": str(target), "pruned": pruned}


def verify_database_backup(input_path: str | Path) -> dict[str, Any]:
    """Validate a control-plane DB backup without modifying it."""
    target = Path(input_path)
    if not target.exists() or not target.is_file():
        raise AppError(ErrorCode.NOT_FOUND, _i18n.L('备份文件不存在: {0}', target), 404)
    with target.open("rb") as fh:
        header = fh.read(16)
    if header.startswith(b"SQLite format 3\x00"):
        try:
            conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
            try:
                row = conn.execute("PRAGMA integrity_check").fetchone()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, _i18n.L('SQLite 备份校验失败: {0}', exc), 500) from exc
        if not row or row[0] != "ok":
            raise AppError(ErrorCode.VALIDATION_ERROR, "SQLite 备份完整性检查失败", 422)
        return {"format": "sqlite", "valid": True, "path": str(target)}
    if header.startswith(b"PGDMP"):
        if shutil.which("pg_restore") is None:
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, "pg_restore 未安装，无法校验 PostgreSQL 备份", 500)
        proc = subprocess.run(
            ["pg_restore", "--list", str(target)],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            message = detail[-1] if detail else f"pg_restore exited {proc.returncode}"
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('PostgreSQL 备份校验失败: {0}', message), 422)
        entries = sum(1 for line in proc.stdout.splitlines() if line.strip() and not line.startswith(";"))
        return {"format": "postgresql", "valid": True, "path": str(target), "entries": entries}
    raise AppError(ErrorCode.VALIDATION_ERROR, "无法识别的备份文件格式", 422)


def list_backups(backup_dir: str | Path, *, verify: bool = False) -> list[dict[str, Any]]:
    """List runtime-* backup files in ``backup_dir``, newest filename first."""
    directory = Path(backup_dir)
    if not directory.is_dir():
        raise AppError(ErrorCode.NOT_FOUND, _i18n.L('备份目录不存在: {0}', directory), 404)
    items: list[dict[str, Any]] = []
    for item in sorted(directory.glob("runtime-*"), key=lambda p: p.name, reverse=True):
        if not item.is_file():
            continue
        if item.suffix == ".db":
            backend = "sqlite"
        elif item.suffix == ".dump":
            backend = "postgresql"
        else:
            continue
        stat = item.stat()
        entry: dict[str, Any] = {
            "path": str(item),
            "filename": item.name,
            "backend": backend,
            "size": stat.st_size,
            "mtime": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        }
        if verify:
            try:
                verify_database_backup(item)
                entry["valid"] = True
            except AppError as exc:
                entry["valid"] = False
                entry["error"] = exc.message
        items.append(entry)
    return items


def _sqlite_integrity_ok(path: Path) -> bool:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
    finally:
        conn.close()
    return bool(row and row[0] == "ok")


def restore_database(input_path: str | Path, target_url: str, *,
                     confirm_restore: bool = False,
                     allow_overwrite: bool = False) -> dict[str, Any]:
    """Restore a verified control-plane backup into ``target_url``."""
    if not confirm_restore:
        raise AppError(ErrorCode.VALIDATION_ERROR, "恢复操作需要显式确认 confirm_restore=True", 422)
    if not str(target_url or "").strip():
        raise AppError(ErrorCode.VALIDATION_ERROR, "目标数据库 URL 未配置", 422)
    source = Path(input_path)
    info = verify_database_backup(source)
    try:
        url = make_url(str(target_url))
    except Exception as exc:  # noqa: BLE001 - SQLAlchemy parse error
        raise AppError(ErrorCode.VALIDATION_ERROR, "目标数据库 URL 无效", 422) from exc
    backend = url.get_backend_name()
    if backend == "sqlite":
        if info["format"] != "sqlite":
            raise AppError(ErrorCode.VALIDATION_ERROR, "备份格式与目标后端不匹配", 422)
        target = url.database
        if not target or target == ":memory:":
            raise AppError(ErrorCode.VALIDATION_ERROR, "SQLite 目标数据库路径无效", 422)
        target_path = Path(target)
        if target_path.resolve() == source.resolve():
            raise AppError(ErrorCode.VALIDATION_ERROR, "恢复目标不能与备份文件相同", 422)
        if target_path.exists():
            if target_path.is_dir():
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('SQLite 恢复目标不是文件: {0}', target_path), 422)
            if target_path.stat().st_size > 0 and not allow_overwrite:
                raise AppError(ErrorCode.CONFLICT, _i18n.L('目标数据库已存在且非空: {0}', target_path), 409)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target_path.with_name(f".{target_path.name}.restore-tmp")
        tmp_path.unlink(missing_ok=True)
        try:
            src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
            dst = sqlite3.connect(str(tmp_path))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
        except sqlite3.Error as exc:
            tmp_path.unlink(missing_ok=True)
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, _i18n.L('SQLite 恢复失败: {0}', exc), 500) from exc
        try:
            if not _sqlite_integrity_ok(tmp_path):
                raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, "SQLite 恢复后完整性检查失败", 500)
            os.replace(tmp_path, target_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        if not _sqlite_integrity_ok(target_path):
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, "SQLite 恢复后完整性检查失败", 500)
        return {"backend": "sqlite", "target": str(target_path), "restored": True}
    if backend == "postgresql":
        if info["format"] != "postgresql":
            raise AppError(ErrorCode.VALIDATION_ERROR, "备份格式与目标后端不匹配", 422)
        if not url.database:
            raise AppError(ErrorCode.VALIDATION_ERROR, "PostgreSQL 目标 URL 缺少数据库名", 422)
        if shutil.which("pg_restore") is None:
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, "pg_restore 未安装，无法恢复 PostgreSQL", 500)
        if shutil.which("psql") is None:
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, "psql 未安装，无法校验目标数据库", 500)
        dsn = URL.create(
            drivername="postgresql", username=url.username, password=None,
            host=url.host, port=url.port, database=url.database, query=url.query,
        ).render_as_string(hide_password=False)
        env = os.environ.copy()
        if url.password is not None:
            env["PGPASSWORD"] = str(url.password)
        try:
            check = subprocess.run(
                ["psql", "-Atqc",
                 "SELECT count(*) FROM information_schema.tables "
                 "WHERE table_schema NOT IN ('pg_catalog','information_schema')",
                 f"--dbname={dsn}"],
                capture_output=True, text=True, check=False, env=env,
            )
        except OSError as exc:
            raise AppError(
                ErrorCode.PLATFORM_OPERATION_FAILED, "PostgreSQL 恢复失败: 无法执行 psql", 500,
            ) from exc
        if check.returncode != 0:
            raise AppError(
                ErrorCode.PLATFORM_OPERATION_FAILED,
                _i18n.L('PostgreSQL 目标数据库检查失败 (psql exited {0}): {1}', check.returncode, _sanitize_stderr(check.stderr)), 500,
            )
        try:
            table_count = int((check.stdout or "").strip() or "0")
        except ValueError:
            table_count = 0
        if table_count > 0 and not allow_overwrite:
            raise AppError(
                ErrorCode.CONFLICT,
                "目标 PostgreSQL 数据库非空；如需覆盖请显式 allow_overwrite=True", 409,
            )
        try:
            proc = subprocess.run(
                ["pg_restore", "--clean", "--if-exists", "--no-owner",
                 "--single-transaction", "--exit-on-error",
                 f"--dbname={dsn}", str(source)],
                capture_output=True, text=True, check=False, env=env,
            )
        except OSError as exc:
            raise AppError(
                ErrorCode.PLATFORM_OPERATION_FAILED, "PostgreSQL 恢复失败: 无法执行 pg_restore", 500,
            ) from exc
        if proc.returncode != 0:
            raise AppError(
                ErrorCode.PLATFORM_OPERATION_FAILED,
                _i18n.L('PostgreSQL 恢复失败 (pg_restore exited {0}): {1}', proc.returncode, _sanitize_stderr(proc.stderr)), 500,
            )
        return {
            "backend": "postgresql",
            "target": url.set(drivername="postgresql").render_as_string(hide_password=True),
            "restored": True,
        }
    raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的数据库后端: {0}', backend), 422)

_erik_seal = "Iw8QGRIJBwgUQEgDSUBSUFJWQAUSCQtATUAIFBQQE1pPTwUSCQtOGBka"
