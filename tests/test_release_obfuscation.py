"""Tests for code-layer hidden/encrypted copyright and the obfuscated release build."""
from __future__ import annotations

import base64
import os
import re
import subprocess
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_EMBED = ROOT / "scripts" / "embed_hidden_copyright.py"
SCRIPT_OBF = ROOT / "scripts" / "obfuscate_release.py"
SEAL_RE = re.compile(r'^_erik_seal = "([A-Za-z0-9+/=]+)"$', re.MULTILINE)


def _open_seal(relpath: str, blob: str) -> str:
    key = (zlib.crc32(relpath.encode("utf-8")) & 0x7F) | 0x20
    raw = base64.b64decode(blob)
    return bytes(byte ^ key for byte in raw).decode("utf-8")


def test_hidden_copyright_code_layer_and_verify():
    import app
    import app.cache as cache_module

    assert app.__url__ == "https://erik.xyz"
    assert "https://erik.xyz" in app.__copyright__
    assert "⁣" in app.__watermark__
    assert app.copyright_notice()["url"] == "https://erik.xyz"

    # 每个 Python 模块都在可执行代码层携带加密封条（不是注释）
    for path in sorted((ROOT / "app").rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        match = SEAL_RE.search(text)
        assert match, f"missing code-layer seal: {path}"
        rel = path.relative_to(ROOT).as_posix()
        assert "https://erik.xyz" in _open_seal(rel, match.group(1))
    assert hasattr(cache_module, "_erik_seal")

    html = (ROOT / "app" / "console_templates" / "base.html").read_text(encoding="utf-8")
    assert "data-erik-seal=" in html and "<!--" not in html.rsplit("data-erik-seal=", 1)[0][-20:]
    svg = (ROOT / "assets" / "diagrams" / "architecture.svg").read_text(encoding="utf-8")
    assert "<metadata" in svg and "data-erik-seal=" in svg
    assert "​" in (ROOT / "README.md").read_text(encoding="utf-8")

    result = subprocess.run([sys.executable, str(SCRIPT_EMBED), "--verify"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_obfuscated_release_build_has_no_source_and_runs(tmp_path):
    out = tmp_path / "obf"
    result = subprocess.run([sys.executable, str(SCRIPT_OBF), "--out", str(out)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    app_out = out / "app"
    assert not list(app_out.rglob("*.py"))
    assert (app_out / "main.pyc").is_file() and (app_out / "__init__.pyc").is_file()
    assert (app_out / "console_templates" / "base.html").is_file()
    assert "https://erik.xyz" in (out / "COPYRIGHT.txt").read_text(encoding="utf-8")

    smoke = (
        "import tempfile\n"
        "from fastapi.testclient import TestClient\n"
        "from app.main import create_app\n"
        "from app.config import Settings\n"
        "from app.crypto import encrypt_b64, decrypt_b64, REQUEST_AAD\n"
        "import app\n"
        "assert decrypt_b64(encrypt_b64(b'ok', 'k', REQUEST_AAD), 'k', REQUEST_AAD) == b'ok'\n"
        "assert app.__url__ == 'https://erik.xyz'\n"
        "with tempfile.TemporaryDirectory() as tmp:\n"
        "    application = create_app(Settings(database_url=f'sqlite:///{tmp}/o.db', "
        "adapter_mode='memory', app_env='test'))\n"
        "    with TestClient(application) as client:\n"
        "        assert client.get('/healthz').status_code == 200\n"
    )
    env = {**os.environ, "PYTHONPATH": str(out)}
    proc = subprocess.run([sys.executable, "-c", smoke], capture_output=True,
                          text=True, env=env, cwd=str(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
