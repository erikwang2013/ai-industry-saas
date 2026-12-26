#!/usr/bin/env python3
"""Embed hidden/encrypted copyright markers in executable code (not comments).

Layers:
- Python modules: module-level encrypted constant ``_erik_seal`` (XOR with a
  per-file key + base64) encoding the copyright notice. It is real executable
  code, not a comment, and survives AST/bytecode conversion.
- HTML pages: hidden DOM node carrying the seal + zero-width watermark, so it
  is markup rather than a comment.
- SVG diagrams: ``<metadata>`` + invisible ``<text>`` node.
- README files: zero-width watermark attached to the visible copyright line.

Usage:
    python scripts/embed_hidden_copyright.py           # embed (idempotent)
    python scripts/embed_hidden_copyright.py --verify  # verify presence
"""
from __future__ import annotations

import argparse
import base64
import re
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COPYRIGHT_TEXT = "Copyright (c) 2026 erik - https://erik.xyz"
WATERMARK_URL = "https://erik.xyz"
ZERO, ONE, SEP = "\u200b", "\u200c", "\u2063"
SEAL_RE = re.compile(r'^_erik_seal = "([A-Za-z0-9+/=]+)"$', re.MULTILINE)
HTML_ATTR_RE = re.compile(r'data-erik-seal="([A-Za-z0-9+/=]+)"')
HTML_SEAL_RE = re.compile(r'data-erik-seal="([0-9a-f]+)"')
HTML_NODE_RE = re.compile(r'\s*<div hidden aria-hidden="true" data-erik-seal="[^"]*">.*?</div>\n?', re.DOTALL)


def encode_watermark(text: str = WATERMARK_URL) -> str:
    bits = "".join(f"{byte:08b}" for byte in text.encode("utf-8"))
    body = "".join(ONE if bit == "1" else ZERO for bit in bits)
    return f"{SEP}{body}{SEP}"


def decode_watermark(blob: str) -> str:
    parts = blob.split(SEP)
    if len(parts) < 3:
        return ""
    bits = "".join("1" if ch == ONE else "0" if ch == ZERO else ""
                   for ch in parts[1] if ch in (ZERO, ONE))
    if not bits or len(bits) % 8:
        return ""
    raw = bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""


WATERMARK = encode_watermark()


def _key_for(relpath: str) -> int:
    """Per-file XOR key derived from the relative path (ties seal to location)."""
    return (zlib.crc32(relpath.encode("utf-8")) & 0x7F) | 0x20


def seal_text(relpath: str, text: str = COPYRIGHT_TEXT) -> str:
    key = _key_for(relpath)
    return base64.b64encode(bytes(byte ^ key for byte in text.encode("utf-8"))).decode("ascii")


def open_seal(relpath: str, blob: str) -> str:
    try:
        key = _key_for(relpath)
        raw = base64.b64decode(blob)
        return bytes(byte ^ key for byte in raw).decode("utf-8")
    except Exception:  # noqa: BLE001 - broken/foreign seal
        return ""


def seal_hex(relpath: str, text: str = COPYRIGHT_TEXT) -> str:
    key = _key_for(relpath)
    return bytes(byte ^ key for byte in text.encode("utf-8")).hex()


def open_seal_hex(relpath: str, blob: str) -> str:
    try:
        key = _key_for(relpath)
        raw = bytes.fromhex(blob)
        return bytes(byte ^ key for byte in raw).decode("utf-8")
    except Exception:  # noqa: BLE001 - broken/foreign seal
        return ""


def _write_if_changed(path: Path, new_text: str, old_text: str) -> bool:
    if new_text == old_text:
        return False
    path.write_text(new_text, encoding="utf-8")
    return True


def stamp_python(path: Path) -> bool:
    rel = path.relative_to(ROOT).as_posix()
    text = path.read_text(encoding="utf-8")
    if SEAL_RE.search(text):
        return False
    blob = seal_text(rel)
    new_text = text.rstrip("\n") + f'\n_erik_seal = "{blob}"\n'
    compile(new_text, str(path), "exec")  # fail fast if appending broke syntax
    return _write_if_changed(path, new_text, text)


def stamp_script(path: Path) -> bool:
    text = path.read_text(encoding="utf-8")
    first_line = text.splitlines()[0] if text else ""
    if "https://erik.xyz" in first_line:
        return False
    header = "# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz\n# SPDX-License-Identifier: Apache-2.0\n"
    if text.startswith("#!"):
        shebang, _, rest = text.partition("\n")
        new_text = f"{shebang}\n{header}{rest}"
    else:
        new_text = header + text
    return _write_if_changed(path, new_text, text)


def stamp_html(path: Path) -> bool:
    rel = path.relative_to(ROOT).as_posix()
    text = path.read_text(encoding="utf-8")
    cleaned = HTML_NODE_RE.sub("", text)
    if "</body>" not in cleaned.lower():
        return False
    blob = seal_hex(rel)
    node = f'<div hidden aria-hidden="true" data-erik-seal="{blob}">{WATERMARK}</div>\n'
    idx = cleaned.lower().rfind("</body>")
    new_text = cleaned[:idx] + node + cleaned[idx:]
    return _write_if_changed(path, new_text, text)


def stamp_svg(path: Path) -> bool:
    rel = path.relative_to(ROOT).as_posix()
    text = path.read_text(encoding="utf-8")
    if HTML_ATTR_RE.search(text) or "<metadata" in text:
        return False
    blob = seal_text(rel)
    new_text = text
    if "</desc>" in new_text:
        meta = (
            f'\n  <metadata id="copyright" data-erik-seal="{blob}">'
            f'{COPYRIGHT_TEXT} {WATERMARK}</metadata>'
        )
        new_text = new_text.replace("</desc>", f"</desc>{meta}", 1)
    hidden = (
        f'\n  <text x="0" y="0" fill="none" opacity="0" aria-hidden="true" '
        f'data-erik-seal="{blob}">{COPYRIGHT_TEXT} {WATERMARK}</text>\n'
    )
    new_text = new_text.replace("</svg>", f"{hidden}</svg>", 1)
    return _write_if_changed(path, new_text, text)


def stamp_markdown(path: Path) -> bool:
    text = path.read_text(encoding="utf-8")
    if WATERMARK in text:
        return False
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if ("版权所有" in line or "Copyright ©" in line) and "erik.xyz" in line:
            newline = "\n" if line.endswith("\n") else ""
            lines[index] = line[: len(line) - len(newline)] + WATERMARK + newline
            return _write_if_changed(path, "".join(lines), text)
    return _write_if_changed(path, text.rstrip("\n") + f"\n{WATERMARK}\n", text)


def targets() -> list[tuple[Path, str]]:
    items: list[tuple[Path, str]] = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        items.append((path, "python"))
    for path in sorted((ROOT / "scripts").glob("*.py")):
        if path.name != "embed_hidden_copyright.py":
            items.append((path, "script"))
    for path in sorted((ROOT / "app" / "console_templates").glob("*.html")):
        items.append((path, "html"))
    for path in sorted((ROOT / "assets" / "diagrams").glob("*.svg")):
        items.append((path, "svg"))
    for name in ("README.md", "README_EN.md"):
        path = ROOT / name
        if path.is_file():
            items.append((path, "markdown"))
    return items


def verify_one(path: Path, kind: str) -> bool:
    rel = path.relative_to(ROOT).as_posix()
    text = path.read_text(encoding="utf-8")
    if kind == "python":
        match = SEAL_RE.search(text)
        return bool(match and WATERMARK_URL in open_seal(rel, match.group(1)))
    if kind == "script":
        return WATERMARK_URL in "\n".join(text.splitlines()[:3])
    if kind == "html":
        if "</body>" not in text.lower():
            return True  # child template inherits base.html seal
        match = HTML_SEAL_RE.search(text)
        return bool(match and WATERMARK_URL in open_seal_hex(rel, match.group(1)))
    if kind == "svg":
        match = HTML_ATTR_RE.search(text)
        return bool(match and WATERMARK_URL in open_seal(rel, match.group(1))
                    and WATERMARK in text)
    if kind == "markdown":
        return WATERMARK in text or decode_watermark(text) == WATERMARK_URL
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="verify markers only")
    args = parser.parse_args()
    if decode_watermark(WATERMARK) != WATERMARK_URL:
        print("watermark encoder self-check failed", file=sys.stderr)
        return 1

    handlers = {
        "python": stamp_python,
        "script": stamp_script,
        "html": stamp_html,
        "svg": stamp_svg,
        "markdown": stamp_markdown,
    }
    changed = 0
    missing: list[str] = []
    for path, kind in targets():
        if args.verify:
            if not verify_one(path, kind):
                missing.append(str(path.relative_to(ROOT)))
            continue
        if handlers[kind](path):
            changed += 1
    if args.verify:
        if missing:
            print("missing hidden copyright:", *missing, sep="\n  ")
            return 1
        print("hidden copyright verify OK")
        return 0
    print(f"hidden copyright embedded; files changed: {changed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
