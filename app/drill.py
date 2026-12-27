# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Backup/restore drill on isolated targets with credential redaction.

shortcut: drills operate on a temp SQLite copy by default; PostgreSQL drills
require an explicit disposable --target-url (no temp PG instance is provisioned).
"""
from __future__ import annotations

import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.engine import URL, make_url

from app.config import get_settings
from app.db import utcnow
from app.db_backup import (
    backup_control_plane, restore_database, verify_database_backup,
)

KEY_TABLES = (
    "erik_tenants", "erik_console_user", "erik_job_run_state",
    "erik_scheduler_task", "erik_pack_registry", "erik_runtime_audit_log",
)
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@")
_SECRET_KV_RE = re.compile(r"(?i)\b(password|passwd|pwd|secret|token)=([^&\s]+)")


class _DrillStepError(Exception):
    pass


def _scrub_text(text: str, secrets: tuple[str, ...] = ()) -> str:
    scrubbed = _URL_CRED_RE.sub(r"\1***@", str(text))
    scrubbed = _SECRET_KV_RE.sub(r"\1=***", scrubbed)
    for secret in secrets:
        if secret:
            scrubbed = scrubbed.replace(secret, "***")
    return scrubbed


def _scrub_obj(value: Any, secrets: tuple[str, ...] = ()) -> Any:
    if isinstance(value, str):
        return _scrub_text(value, secrets)
    if isinstance(value, dict):
        return {key: _scrub_obj(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_obj(item, secrets) for item in value]
    return value


def redact_database_url(url: Any) -> str | None:
    """Hide credentials in a database URL (used in every drill report/error)."""
    if url is None:
        return None
    text = str(url).strip()
    if not text:
        return ""
    try:
        return make_url(text).render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001 - invalid URL still needs credential scrubbing
        return _scrub_text(text)


def _url_secrets(*urls: Any) -> tuple[str, ...]:
    found: list[str] = []
    for raw in urls:
        if not raw:
            continue
        try:
            password = make_url(str(raw)).password
        except Exception:  # noqa: BLE001 - invalid URL has no parsed secret
            password = None
        if password and str(password) not in found:
            found.append(str(password))
    return tuple(found)


def _error_message(exc: BaseException) -> str:
    message = getattr(exc, "message", None) or str(exc)
    code = getattr(exc, "code", None)
    text = f"{code}: {message}" if code else str(message)
    return text or type(exc).__name__


def _url_identity(url: URL) -> str:
    return url._replace(password=None).render_as_string(hide_password=False)


def _preflight_backup_restore(
    source_raw: Any, target_raw: Any, work_root: Path | None,
) -> tuple[dict[str, Any], list[dict], list[str]]:
    checks: list[dict] = []
    errors: list[str] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            errors.append(f"{name}: {detail}" if detail else name)

    info: dict[str, Any] = {
        "source_backend": None, "target_backend": None,
        "source_url": None, "target_url": None, "default_target": False,
    }
    try:
        source_url = make_url(str(source_raw or "").strip())
    except Exception:  # noqa: BLE001 - reported as preflight failure
        source_url = None
        add("source_url", False, "源数据库 URL 无效")
    if source_url is not None:
        backend = source_url.get_backend_name()
        info["source_url"] = source_url
        info["source_backend"] = backend
        if backend not in ("sqlite", "postgresql"):
            add("source_backend", False, f"不支持的数据库后端: {backend}")
        elif backend == "sqlite":
            db_path = source_url.database
            if not db_path or db_path == ":memory:":
                add("source_exists", False, "SQLite 内存库无法演练")
            else:
                exists = Path(db_path).is_file()
                add("source_exists", exists,
                    f"SQLite 源数据库文件{'存在' if exists else '不存在'}: {db_path}")
        else:
            missing = [tool for tool in ("pg_dump", "pg_restore") if shutil.which(tool) is None]
            add("tools", not missing,
                ("缺少工具: " + ", ".join(missing)) if missing else "pg_dump/pg_restore 可用")

    wants_default = not str(target_raw or "").strip()
    if wants_default:
        if info["source_backend"] == "postgresql":
            add("target_url", False,
                "PostgreSQL 演练必须显式提供 --target-url（默认仅使用隔离临时 SQLite 目标）")
        else:
            info["target_backend"] = "sqlite"
            info["default_target"] = True
            if work_root is not None:
                info["target_url"] = make_url(f"sqlite:///{work_root / 'restored.db'}")
                add("target_url", True, "使用隔离临时 SQLite 目标")
            else:
                add("target_url", True, "运行期自动创建隔离临时 SQLite 目标")
    else:
        try:
            target = make_url(str(target_raw).strip())
        except Exception:  # noqa: BLE001
            target = None
            add("target_url", False, "目标数据库 URL 无效")
        if target is not None:
            tbackend = target.get_backend_name()
            info["target_url"] = target
            info["target_backend"] = tbackend
            if tbackend not in ("sqlite", "postgresql"):
                add("target_backend", False, f"不支持的目标数据库后端: {tbackend}")
            elif tbackend != info["source_backend"]:
                add("backend_match", False,
                    f"源 ({info['source_backend']}) 与目标 ({tbackend}) 后端不一致")
            elif tbackend == "postgresql":
                same = (
                    source_url is not None
                    and _url_identity(source_url) == _url_identity(target)
                )
                add("target_not_source", not same,
                    "恢复目标不能与源数据库相同" if same else "目标为独立 PostgreSQL 地址")
            else:
                tpath = target.database
                if not tpath or tpath == ":memory:":
                    add("target_path", False, "SQLite 目标数据库路径无效")
                else:
                    tp = Path(tpath)
                    src_db = source_url.database if source_url is not None else None
                    same = bool(
                        src_db and src_db != ":memory:"
                        and tp.resolve() == Path(src_db).resolve()
                    )
                    add("target_not_source", not same,
                        "恢复目标不能与源数据库相同" if same else "恢复目标与源库隔离")
                    if tp.exists() and tp.is_file() and tp.stat().st_size > 0:
                        add("target_empty", False, f"SQLite 恢复目标已存在且非空: {tp}")
    return info, checks, errors


def _run_step(name: str, fn, steps: list[dict], timings: dict[str, float]) -> Any:
    started = time.monotonic()
    try:
        value = fn()
    except Exception as exc:  # noqa: BLE001 - recorded in drill report
        duration = time.monotonic() - started
        timings[f"{name}_seconds"] = round(duration, 4)
        message = _error_message(exc)
        steps.append({"name": name, "status": "failed",
                      "duration_ms": round(duration * 1000, 2), "error": message})
        raise _DrillStepError(message) from exc
    duration = time.monotonic() - started
    timings[f"{name}_seconds"] = round(duration, 4)
    steps.append({"name": name, "status": "ok",
                  "duration_ms": round(duration * 1000, 2)})
    return value


def _sqlite_restore_check(target_path: Path) -> dict[str, Any]:
    if not target_path.is_file():
        raise RuntimeError(f"恢复目标文件不存在: {target_path}")
    conn = sqlite3.connect(f"file:{target_path}?mode=ro", uri=True)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        conn.close()
    integrity_ok = bool(row and row[0] == "ok")
    present = [name for name in KEY_TABLES if name in tables]
    missing = [name for name in KEY_TABLES if name not in tables]
    return {
        "backend": "sqlite",
        "ok": integrity_ok and not missing,
        "integrity_check": "ok" if integrity_ok else str(row[0] if row else "failed"),
        "table_count": len(tables),
        "key_tables_present": present,
        "missing_key_tables": missing,
    }


def run_backup_restore_drill(database_url: str | None = None, *,
                             target_url: str | None = None,
                             backup_dir: str | None = None,
                             work_dir: str | None = None,
                             dry_run: bool = False,
                             keep_workdir: bool = False,
                             now: datetime | None = None,
                             settings: Any = None) -> dict[str, Any]:
    """Backup -> verify -> restore -> integrity drill on isolated targets."""
    started_at = utcnow().isoformat()
    started = time.monotonic()
    source_raw = database_url
    if source_raw is None:
        source_raw = settings.database_url if settings is not None else get_settings().database_url
    secrets = _url_secrets(source_raw, target_url)
    auto_workdir = False
    work_root: Path | None = Path(work_dir) if work_dir else None
    setup_errors: list[str] = []
    if work_root is not None:
        try:
            work_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            setup_errors.append("work_dir: 无法创建工作目录")
            work_root = None
    elif not dry_run:
        work_root = Path(tempfile.mkdtemp(prefix="aiis-drill-"))
        auto_workdir = True

    if backup_dir:
        backup_dir_path: Path | None = Path(backup_dir)
    elif work_root is not None:
        backup_dir_path = work_root / "backups"
    else:
        backup_dir_path = None

    info, checks, errors = _preflight_backup_restore(source_raw, target_url, work_root)
    errors = setup_errors + errors
    preflight_ok = not errors
    source_display = redact_database_url(source_raw)
    target_parsed = info.get("target_url")
    if target_parsed is not None:
        target_display = redact_database_url(
            target_parsed.render_as_string(hide_password=False))
    elif info.get("target_backend") == "sqlite":
        target_display = "sqlite:///<isolated-temp-workdir>/restored.db"
    else:
        target_display = None

    steps: list[dict] = []
    timings: dict[str, float] = {}
    integrity: dict[str, Any] | None = None
    warnings: list[str] = []
    backup_path: Path | None = None
    backup_result: dict[str, Any] | None = None
    rpo: float | None = None
    rto: float | None = None
    error: str | None = None
    ok = False
    result = "failed"

    if dry_run or not preflight_ok:
        if dry_run and preflight_ok:
            result = "planned"
            ok = True
            steps = [
                {"name": name, "status": "skipped", "duration_ms": 0.0}
                for name in ("backup", "verify", "restore", "integrity")
            ]
        else:
            error = "；".join(errors) or None
        report = {
            "drill": "backup_restore",
            "dry_run": bool(dry_run),
            "result": result,
            "ok": ok,
            "started_at": started_at,
            "finished_at": utcnow().isoformat(),
            "duration_seconds": round(time.monotonic() - started, 4),
            "source": {"backend": info.get("source_backend"), "url": source_display},
            "target": {
                "backend": info.get("target_backend"), "url": target_display,
                "isolated_default": bool(info.get("default_target")),
            },
            "backup_dir": str(backup_dir_path) if backup_dir_path is not None else None,
            "work_dir": str(work_root) if work_root is not None else None,
            "work_dir_retained": bool(work_root is not None and work_root.exists()),
            "preflight": {"ok": preflight_ok, "checks": checks, "errors": errors},
            "steps": steps,
            "backup_file": None,
            "timings": {**timings, "total_seconds": round(time.monotonic() - started, 4)},
            "rpo_estimate_seconds": None,
            "rto_estimate_seconds": None,
            "integrity": None,
            "warnings": warnings,
            "error": error,
        }
        if auto_workdir and not keep_workdir and work_root is not None:
            shutil.rmtree(work_root, ignore_errors=True)
        return _scrub_obj(report, secrets)

    assert work_root is not None and backup_dir_path is not None and target_parsed is not None
    target_effective = target_parsed.render_as_string(hide_password=False)
    source_backend = info.get("source_backend")
    target_backend = info.get("target_backend")
    restore_started: float | None = None
    verify_info: dict[str, Any] = {}
    try:
        def do_backup():
            return backup_control_plane(
                source_raw, str(backup_dir_path), retention_days=0, now=now)

        backup_result = _run_step("backup", do_backup, steps, timings)
        backup_path = Path(backup_result["path"])
        steps[-1]["detail"] = {
            "backend": backup_result.get("backend"),
            "file": backup_path.name,
            "size_bytes": backup_path.stat().st_size if backup_path.exists() else 0,
        }

        verify_info = _run_step(
            "verify", lambda: verify_database_backup(backup_path), steps, timings)
        steps[-1]["detail"] = dict(verify_info)
        if not verify_info.get("valid"):
            raise _DrillStepError("备份校验未通过")

        restore_started = time.monotonic()
        restored = _run_step(
            "restore",
            lambda: restore_database(
                backup_path, target_effective, confirm_restore=True),
            steps, timings,
        )
        steps[-1]["detail"] = {
            "backend": restored.get("backend"),
            "target": redact_database_url(target_effective),
            "restored": bool(restored.get("restored")),
        }

        if target_backend == "sqlite":
            sqlite_target = Path(target_parsed.database or "")
            integrity = _run_step(
                "integrity",
                lambda: _sqlite_restore_check(sqlite_target),
                steps, timings,
            )
            steps[-1]["detail"] = dict(integrity)
            if not integrity.get("ok"):
                steps[-1]["status"] = "failed"
                reason = (
                    "恢复后 SQLite 完整性检查失败"
                    if integrity.get("integrity_check") != "ok"
                    else "恢复后缺少关键表: " + ", ".join(integrity.get("missing_key_tables", []))
                )
                steps[-1]["error"] = reason
                raise _DrillStepError(reason)
        else:
            def do_pg_integrity():
                entries = int(verify_info.get("entries") or 0)
                return {
                    "backend": "postgresql",
                    "ok": entries > 0,
                    "method": "pg_restore_exit_code",
                    "entries": entries,
                    "key_tables_checked": False,
                    "note": "PostgreSQL 恢复后未直连目标做表级校验，仅验证备份条目与 pg_restore 退出码",
                }

            integrity = _run_step("integrity", do_pg_integrity, steps, timings)
            steps[-1]["detail"] = dict(integrity)
            warnings.append(integrity["note"])
            if not integrity.get("ok"):
                steps[-1]["status"] = "failed"
                steps[-1]["error"] = "PostgreSQL 备份条目为空"
                raise _DrillStepError("PostgreSQL 备份条目为空")

        verified_at = time.monotonic()
        assert restore_started is not None
        rto = round(max(0.0, verified_at - restore_started), 4)
        if backup_path.exists():
            rpo = round(max(0.0, time.time() - backup_path.stat().st_mtime), 3)
        ok = True
        result = "succeeded"
    except _DrillStepError as exc:
        error = str(exc)
    except Exception as exc:  # noqa: BLE001 - drill boundary
        error = _error_message(exc)
    finally:
        if auto_workdir and not keep_workdir and work_root is not None:
            shutil.rmtree(work_root, ignore_errors=True)

    report = {
        "drill": "backup_restore",
        "dry_run": False,
        "result": result,
        "ok": ok,
        "started_at": started_at,
        "finished_at": utcnow().isoformat(),
        "duration_seconds": round(time.monotonic() - started, 4),
        "source": {"backend": source_backend, "url": source_display},
        "target": {
            "backend": target_backend, "url": target_display,
            "isolated_default": bool(info.get("default_target")),
        },
        "backup_dir": str(backup_dir_path),
        "work_dir": str(work_root),
        "work_dir_retained": bool(work_root.exists()),
        "preflight": {"ok": preflight_ok, "checks": checks, "errors": errors},
        "steps": steps,
        "backup_file": backup_path.name if backup_path is not None else None,
        "timings": {**timings, "total_seconds": round(time.monotonic() - started, 4)},
        "rpo_estimate_seconds": rpo,
        "rto_estimate_seconds": rto,
        "integrity": integrity,
        "warnings": warnings,
        "error": error,
    }
    return _scrub_obj(report, secrets)
_erik_seal = "cFxDSkFaVFtHExtQGhMBAwEFE1ZBWlgTHhNbR0dDQAkcHFZBWlgdS0pJ"
