"""One-click installer script checks (syntax, help, dry-run and safety markers)."""
from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install.sh"


def _run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), *args], cwd=cwd or ROOT,
        capture_output=True, text=True, timeout=30,
    )


def test_install_script_exists_executable_and_valid_syntax():
    assert SCRIPT.is_file()
    assert SCRIPT.stat().st_mode & 0o111
    proc = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


def test_install_script_help_lists_one_click_options():
    proc = _run("--help")
    assert proc.returncode == 0, proc.stderr
    for option in ("--docker", "--local", "--port", "--dir", "--no-start", "--foreground", "--dry-run"):
        assert option in proc.stdout
    assert "curl -fsSL" in proc.stdout
    assert "erikwang2013/ai-industry-saas" in proc.stdout


def test_install_script_dry_run_plans_without_mutating(tmp_path):
    env_file = ROOT / ".env"
    existed = env_file.exists()
    proc = _run("--dry-run", "--no-start", "--port", "8123", cwd=tmp_path)
    # From a non-repo cwd the script plans to clone into the default target dir, still no-op.
    assert proc.returncode == 0, proc.stderr
    assert "演练模式" in proc.stdout
    assert "8123" in proc.stdout
    assert env_file.exists() == existed


def test_install_script_rejects_invalid_port():
    proc = _run("--port", "not-a-port")
    assert proc.returncode != 0
    assert "端口" in proc.stderr


def test_install_script_contains_required_safety_and_modes():
    text = SCRIPT.read_text(encoding="utf-8")
    for marker in (
        "scripts/migration_guard.py check",
        "alembic upgrade head",
        "docker compose up -d --build",
        "chmod 600 .env",
        "APP_ENV=production",
        "BOOTSTRAP_ADMIN_PASSWORD",
        "SNAPSHOT_ENCRYPTION_KEY",
    ):
        assert marker in text
