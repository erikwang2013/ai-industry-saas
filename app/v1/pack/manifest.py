# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Industry pack manifest loading, checksums, version constraints and capability checks."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.orm import Session

from app.adapters.capabilities import DEFAULT_CAPABILITY_MATRIX
from app.config import get_settings
from app.constants import CAPABILITY_LEVELS, PLATFORMS

SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
PARTIAL_VERSION_RE = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
COMPARATOR_RE = re.compile(r"^(>=|<=|==|!=|>|<|=)?(.+)$")
COUNT_KEYS = ("tables", "roles", "forms", "automations", "agents", "dashboards")


class ManifestError(ValueError):
    """Raised when a pack directory cannot be loaded or parsed."""


@dataclass
class LoadedPack:
    path: Path
    manifest: dict[str, Any]
    files: dict[str, Any]
    checksum: str
    counts: dict[str, int]
    resources: dict[str, Any]
    raw_files: dict[str, bytes] = field(default_factory=dict)
    entrypoint_hashes: dict[str, str] = field(default_factory=dict)


def canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def json_safe(value: Any) -> Any:
    """Round-trip through JSON so YAML dates / tuples are storable in JSON columns."""
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def compute_checksum(manifest: dict[str, Any], entrypoint_files: dict[str, Any] | None = None) -> str:
    """SHA-256 over canonical manifest + sha256 of each entrypoint file's content."""
    manifest_doc = {
        k: v for k, v in (manifest or {}).items() if k not in ("signature", "definitions")
    }
    entries: dict[str, str] = {}
    for name, content in (entrypoint_files or {}).items():
        if isinstance(content, str):
            content = content.encode("utf-8")
        elif not isinstance(content, (bytes, bytearray)):
            content = canonical_json(content).encode("utf-8")
        entries[name] = hashlib.sha256(bytes(content)).hexdigest()
    payload = {"manifest": manifest_doc, "entrypoints": entries}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _parse_structured(raw: bytes, suffix: str, filename: str) -> Any:
    try:
        text = raw.decode("utf-8")
        if suffix.lower() == ".json":
            return json.loads(text)
        return yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001 - surfaced as ManifestError
        raise ManifestError(f"failed to parse {filename}: {exc}") from exc


def _as_items(doc: Any, key: str) -> list[Any]:
    if isinstance(doc, dict):
        items = doc.get(key)
        return items if isinstance(items, list) else []
    return doc if isinstance(doc, list) else []


def compute_counts(files: dict[str, Any]) -> dict[str, int]:
    return {
        "tables": len(_as_items(files.get("entities"), "entities")),
        "roles": len(_as_items(files.get("roles"), "roles")),
        "forms": len(_as_items(files.get("forms"), "forms")),
        "automations": len(_as_items(files.get("automations"), "automations")),
        "agents": len(_as_items(files.get("agents"), "agents")),
        "dashboards": len(_as_items(files.get("dashboards"), "dashboards")),
    }


def load_pack_dir(pack_dir: str | Path) -> LoadedPack:
    path = Path(pack_dir)
    if not path.is_dir():
        raise ManifestError(f"pack directory not found: {path}")
    base = path.resolve()
    manifest_path = None
    for candidate in ("manifest.yaml", "manifest.yml", "manifest.json"):
        p = path / candidate
        if p.is_file():
            manifest_path = p
            break
    if manifest_path is None:
        raise ManifestError(f"manifest.yaml not found in {path}")
    manifest = _parse_structured(manifest_path.read_bytes(), manifest_path.suffix, manifest_path.name)
    if not isinstance(manifest, dict):
        raise ManifestError("manifest must be a mapping")

    entrypoints = manifest.get("entrypoints") or {}
    if not isinstance(entrypoints, dict):
        raise ManifestError("manifest.entrypoints must be a mapping")

    files: dict[str, Any] = {}
    raw_files: dict[str, bytes] = {}
    hashes: dict[str, str] = {}
    for name, rel in entrypoints.items():
        if not isinstance(rel, str) or not rel:
            raise ManifestError(f"entrypoint {name!r} path must be a non-empty string")
        target = (path / rel).resolve()
        if not target.is_relative_to(base):
            raise ManifestError(f"entrypoint {name} escapes pack directory: {rel}")
        if not target.is_file():
            raise ManifestError(f"entrypoint {name} file not found: {rel}")
        raw = target.read_bytes()
        files[name] = _parse_structured(raw, target.suffix, rel)
        raw_files[name] = raw
        hashes[name] = hashlib.sha256(raw).hexdigest()

    checksum = compute_checksum(manifest, raw_files)
    counts = compute_counts(files)

    entities = _as_items(files.get("entities"), "entities")
    fields_total = sum(len(e.get("fields") or []) for e in entities if isinstance(e, dict))
    resources = {
        **counts,
        "fields": fields_total,
        "dictionaries": len(_as_items(files.get("dictionaries"), "dictionaries")),
        "coding_rules": len(_as_items(files.get("coding_rules"), "coding_rules")),
        "poka_yoke": len(_as_items(files.get("poka_yoke"), "poka_yoke")),
    }
    return LoadedPack(
        path=path,
        manifest=manifest,
        files=files,
        checksum=checksum,
        counts=counts,
        resources=resources,
        raw_files=raw_files,
        entrypoint_hashes=hashes,
    )


# --- version helpers -------------------------------------------------------

def is_semver(version: Any) -> bool:
    return isinstance(version, str) and bool(SEMVER_RE.match(version.strip()))


def _version_key(version: str) -> tuple[int, int, int, int, str]:
    m = SEMVER_RE.match(str(version).strip())
    if not m:
        raise ValueError(f"invalid SemVer: {version!r}")
    pre = m.group(4)
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), 1 if pre is None else 0, pre or ""


def _partial_key(part: str) -> tuple[int, int, int, int, str]:
    m = PARTIAL_VERSION_RE.match(part.strip())
    if not m:
        raise ValueError(f"invalid version in constraint: {part!r}")
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    pre = m.group(4)
    return major, minor, patch, 1 if pre is None else 0, pre or ""


def parse_constraint(constraint: str) -> list[tuple[str, tuple[int, int, int, int, str]]]:
    if not isinstance(constraint, str) or not constraint.strip():
        raise ValueError("version constraint must be a non-empty string")
    normalized = re.sub(r"(>=|<=|==|!=|>|<|=)\s+", r"\1", constraint.strip())
    tokens = [t for t in re.split(r"[\s,]+", normalized) if t]
    if not tokens:
        raise ValueError("empty version constraint")
    result = []
    for token in tokens:
        m = COMPARATOR_RE.match(token)
        if not m:
            raise ValueError(f"invalid constraint token: {token!r}")
        op = m.group(1) or "=="
        if op == "=":
            op = "=="
        result.append((op, _partial_key(m.group(2))))
    return result


def version_satisfies(version: str, constraint: str) -> bool:
    key = _version_key(version)
    for op, target in parse_constraint(constraint):
        ok = {
            ">=": key >= target,
            "<=": key <= target,
            ">": key > target,
            "<": key < target,
            "==": key == target,
            "!=": key != target,
        }[op]
        if not ok:
            return False
    return True


def check_core_version(constraint: str, core_version: str | None = None) -> bool:
    return version_satisfies(core_version or get_settings().core_version, constraint)


# --- naming / capabilities -------------------------------------------------

def platform_table_name(pack_id: str, table_key: str, namespace: str | None = None) -> str:
    name = f"{pack_id.lower()}_{table_key}"
    return f"{namespace}_{name}" if namespace else name


def get_capability_matrix(platform: str, db: Session | None = None) -> dict[str, str]:
    """DB platform_capability rows win; otherwise the built-in default matrix."""
    if db is not None:
        from app.models import PlatformCapability

        rows = db.query(PlatformCapability).filter(PlatformCapability.platform == platform).all()
        if rows:
            return {r.capability: r.level for r in rows}
    return dict(DEFAULT_CAPABILITY_MATRIX.get(platform, {}))


def evaluate_platform_capabilities(
    manifest: dict[str, Any],
    platform: str,
    matrix: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (entries, blockers, warnings) for one platform's required capabilities."""
    platforms_cfg = manifest.get("platforms") if isinstance(manifest.get("platforms"), dict) else {}
    pcfg = platforms_cfg.get(platform)
    if not isinstance(pcfg, dict):
        blocker = {
            "code": "PACK_INCOMPATIBLE",
            "path": f"platforms.{platform}",
            "message": f"pack does not support platform {platform}",
        }
        return [], [blocker], []
    fallback_allow = set(platforms_cfg.get("fallback_allow") or [])
    required = pcfg.get("capabilities_required")
    required = required if isinstance(required, list) else []
    entries: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for cap in required:
        level = matrix.get(cap)
        if level in CAPABILITY_LEVELS:
            entries.append({
                "platform": platform, "capability": cap, "level": level,
                "required": True, "fallback": False, "note": "",
            })
        elif cap in fallback_allow:
            entries.append({
                "platform": platform, "capability": cap, "level": "service_fallback",
                "required": True, "fallback": True,
                "note": f"{cap} unavailable on {platform}; allowed by fallback_allow, service fallback registered",
            })
            warnings.append({
                "code": "PLATFORM_CAPABILITY_FALLBACK",
                "path": f"platforms.{platform}.capabilities_required",
                "message": f"{cap} missing on {platform}; using fallback_allow",
            })
        else:
            entries.append({
                "platform": platform, "capability": cap, "level": level or "missing",
                "required": True, "fallback": False, "note": "missing",
            })
            blockers.append({
                "code": "PLATFORM_CAPABILITY_MISSING",
                "path": f"platforms.{platform}.capabilities_required",
                "platform": platform,
                "capability": cap,
                "message": f"capability {cap} missing/unsupported on {platform} and not in fallback_allow",
            })
    return entries, blockers, warnings


def form_callback_level(matrix: dict[str, str]) -> str | None:
    return matrix.get("form.callback")


def dashboard_capability_level(matrix: dict[str, str]) -> str | None:
    level = matrix.get("dashboard")
    return level if level is not None else matrix.get("dashboard.native")


def automation_capability_level(matrix: dict[str, str]) -> str | None:
    level = matrix.get("automation.native")
    return level if level is not None else matrix.get("automation")
_erik_seal = "NxsEDQYdExwAVFwXXVRGREZCVBEGHR9UWVQcAAAEB05bWxEGHR9aDA0O"
