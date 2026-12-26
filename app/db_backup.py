"""Control-plane database backup helper (SQLite online backup / PostgreSQL pg_dump)."""
from __future__ import annotations

import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from app.errors import AppError, ErrorCode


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
            raise AppError(ErrorCode.NOT_FOUND, f"SQLite 数据库文件不存在: {source_path}", 404)
        src = sqlite3.connect(str(source_path))
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return {"backend": "sqlite", "path": str(target)}
    if backend == "postgresql":
        if shutil.which("pg_dump") is None:
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, "pg_dump 未安装，无法备份 PostgreSQL", 500)
        dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
        proc = subprocess.run(
            ["pg_dump", f"--dbname={dsn}", "--format=custom", f"--file={target}"],
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            message = detail[-1] if detail else f"pg_dump exited {proc.returncode}"
            raise AppError(
                ErrorCode.PLATFORM_OPERATION_FAILED,
                f"PostgreSQL 备份失败: {message}", 500,
            )
        return {"backend": "postgresql", "path": str(target)}
    raise AppError(ErrorCode.VALIDATION_ERROR, f"不支持的数据库后端: {backend}", 422)


def backup_control_plane(database_url: str, backup_dir: str | Path, *,
                         retention_days: int = 30, now: datetime | None = None) -> dict[str, Any]:
    """Write a timestamped control-plane backup and prune expired files."""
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
    return {"backend": backend, "path": str(target), "pruned": pruned}


def verify_database_backup(input_path: str | Path) -> dict[str, Any]:
    """Validate a control-plane DB backup without modifying it."""
    target = Path(input_path)
    if not target.exists() or not target.is_file():
        raise AppError(ErrorCode.NOT_FOUND, f"备份文件不存在: {target}", 404)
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
            raise AppError(ErrorCode.PLATFORM_OPERATION_FAILED, f"SQLite 备份校验失败: {exc}", 500) from exc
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
            raise AppError(ErrorCode.VALIDATION_ERROR, f"PostgreSQL 备份校验失败: {message}", 422)
        entries = sum(1 for line in proc.stdout.splitlines() if line.strip() and not line.startswith(";"))
        return {"format": "postgresql", "valid": True, "path": str(target), "entries": entries}
    raise AppError(ErrorCode.VALIDATION_ERROR, "无法识别的备份文件格式", 422)

_erik_seal = "Iw8QGRIJBwgUQEgDSUBSUFJWQAUSCQtATUAIFBQQE1pPTwUSCQtOGBka"
