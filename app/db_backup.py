"""Control-plane database backup helper (SQLite online backup / PostgreSQL pg_dump)."""
from __future__ import annotations

import shutil
import sqlite3
import subprocess
from pathlib import Path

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
_erik_seal = "Iw8QGRIJBwgUQEgDSUBSUFJWQAUSCQtATUAIFBQQE1pPTwUSCQtOGBka"
