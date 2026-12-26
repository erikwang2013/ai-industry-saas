"""Tests for scripts/migration_guard.py migration chain validation."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "migration_guard.py"


def _migration(revision: str, down_revision: str | None) -> str:
    down = "None" if down_revision is None else repr(down_revision)
    return (
        '"""test migration"""\n'
        "from __future__ import annotations\n\n"
        f"revision = {revision!r}\n"
        f"down_revision = {down}\n"
    )


def _versions(tmp_path: Path, files: dict[str, tuple[str, str | None]]) -> Path:
    versions = tmp_path / "versions"
    versions.mkdir(parents=True)
    for name, (revision, down) in files.items():
        (versions / name).write_text(_migration(revision, down), encoding="utf-8")
    return versions


def _run(versions: Path | None = None, *extra: str) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(SCRIPT), "check"]
    if versions is not None:
        cmd += ["--dir", str(versions)]
    cmd += list(extra)
    return subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT)


def test_normal_chain_passes_and_reports_head(tmp_path):
    versions = _versions(tmp_path, {
        "0001_init.py": ("0001", None),
        "0002_next.py": ("0002", "0001"),
        "0003_last.py": ("0003", "0002"),
    })
    result = _run(versions)
    assert result.returncode == 0, result.stderr
    assert "head: 0003" in result.stdout
    assert "chain: 0001 -> 0002 -> 0003" in result.stdout


def test_annotated_assignments_are_parsed(tmp_path):
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "0001.py").write_text('revision: str = "0001"\ndown_revision: str | None = None\n', encoding="utf-8")
    (versions / "0002.py").write_text(
        'revision: str = "0002"\ndown_revision: str | None = "0001"\n', encoding="utf-8"
    )
    result = _run(versions)
    assert result.returncode == 0, result.stderr
    assert "head: 0002" in result.stdout


def test_expected_head_passes_and_mismatch_fails(tmp_path):
    versions = _versions(tmp_path, {"0001.py": ("0001", None), "0002.py": ("0002", "0001")})
    assert _run(versions, "--expected-head", "0002").returncode == 0
    mismatch = _run(versions, "--expected-head", "0001")
    assert mismatch.returncode != 0
    assert "0002" in mismatch.stderr and "0001" in mismatch.stderr


def test_duplicate_revision_fails(tmp_path):
    versions = _versions(tmp_path, {
        "0001_a.py": ("0001", None),
        "0001_b.py": ("0001", "0001"),
    })
    result = _run(versions)
    assert result.returncode != 0
    assert "重复 revision" in result.stderr


def test_two_heads_fails(tmp_path):
    versions = _versions(tmp_path, {
        "0001.py": ("0001", None),
        "0002a.py": ("0002a", "0001"),
        "0002b.py": ("0002b", "0001"),
    })
    result = _run(versions)
    assert result.returncode != 0
    assert "多个 head" in result.stderr
    assert "分叉" in result.stderr


def test_broken_chain_fails(tmp_path):
    versions = _versions(tmp_path, {
        "0001.py": ("0001", None),
        "0002.py": ("0002", "missing"),
    })
    result = _run(versions)
    assert result.returncode != 0
    assert "断链" in result.stderr


def test_cycle_fails(tmp_path):
    versions = _versions(tmp_path, {
        "0001.py": ("0001", "0002"),
        "0002.py": ("0002", "0001"),
    })
    result = _run(versions)
    assert result.returncode != 0
    assert "环" in result.stderr


def test_merge_revision_is_rejected(tmp_path):
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "0001.py").write_text(
        'revision = "0001"\ndown_revision = ("0000a", "0000b")\n', encoding="utf-8"
    )
    result = _run(versions)
    assert result.returncode != 0
    assert "多父节点" in result.stderr


def test_missing_revision_fails(tmp_path):
    versions = _versions(tmp_path, {"0001.py": ("0001", None)})
    (versions / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    result = _run(versions)
    assert result.returncode != 0
    assert "缺少 revision" in result.stderr


def test_empty_versions_dir_fails(tmp_path):
    versions = tmp_path / "versions"
    versions.mkdir()
    result = _run(versions)
    assert result.returncode != 0
    assert "未找到迁移文件" in result.stderr


def test_current_alembic_chain_passes_and_is_adaptive():
    result = _run()
    assert result.returncode == 0, result.stderr
    fields = dict(line.split(": ", 1) for line in result.stdout.splitlines() if ": " in line)
    head = fields["head"]
    assert head
    assert int(fields["revisions"]) >= 4
    check = _run(None, "--expected-head", head)
    assert check.returncode == 0, check.stderr


def test_help_lists_check_command():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, cwd=ROOT
    )
    assert result.returncode == 0
    assert "check" in result.stdout
