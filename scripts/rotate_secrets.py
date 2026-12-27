#!/usr/bin/env python3
# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Secret safety validation and rotation planning for ai-industry-saas.

This tool is read-only and side-effect free: it never connects to a cluster, never
mutates production Secrets, and never prints secret values. ``validate`` checks the
required/weak/placeholder configuration; ``plan`` produces rotation steps, compatibility
notes and a redacted Kubernetes Secret patch dry-run command.

Usage:
    python scripts/rotate_secrets.py validate [--env-file .env] [--json]
    python scripts/rotate_secrets.py plan [--namespace NS] [--secret NAME]
                                          [--deployment NAME] [--key KEY ...] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any

PLACEHOLDER_MARKERS = ("REPLACE_ME",)
DEFAULT_INSECURE_SECRETS = {"", "dev-change-me-in-production", "change-me-in-production", "changeme"}
DEFAULT_INSECURE_PASSWORDS = {"admin123456"}
MIN_SECRET_LENGTH = 16
MIN_PASSWORD_LENGTH = 8
ROTATION_KEYS = ("SECRET_KEY", "SNAPSHOT_ENCRYPTION_KEY", "API_ENCRYPTION_KEY", "BOOTSTRAP_ADMIN_PASSWORD")
DEFAULT_PLAN_KEYS = ("SECRET_KEY", "SNAPSHOT_ENCRYPTION_KEY")
NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

COMPATIBILITY_NOTES: dict[str, list[str]] = {
    "SECRET_KEY": [
        "SECRET_KEY signs hosted form/QA tokens (HMAC) and is the API payload-encryption fallback key.",
        "Console sessions are database-backed opaque tokens and are not invalidated by this rotation.",
        "There is no dual-key verification: in-flight form/QA tokens issued before the restart fail "
        "after the rollout and must be re-issued; rotate in a low-traffic window.",
    ],
    "SNAPSHOT_ENCRYPTION_KEY": [
        "Tenant snapshots are encrypted at rest with AES-256-GCM (AIISGCM1 prefix); there is no dual-key reader.",
        "Snapshots written with the old key cannot be decrypted with the new key: keep the old key in the "
        "offline vault until old snapshots expire/are re-encrypted, and never destroy it before a restore drill.",
        "To migrate old snapshots, decrypt/restore them under a deployment using the old key, then export new "
        "snapshots under the new key and verify with `python -m app.cli tenant verify-backup <id>`.",
    ],
    "API_ENCRYPTION_KEY": [
        "API envelope encryption (X-Payload-Encryption: aes-256-gcm) applies only to in-flight requests/responses.",
        "Clients and the server must switch keys in the same window or requests fail authentication/decryption.",
        "No persisted data depends on this key; rolling restart is the low-downtime cutover.",
    ],
    "BOOTSTRAP_ADMIN_PASSWORD": [
        "BOOTSTRAP_ADMIN_PASSWORD is only consumed during first-run bootstrap on an empty database.",
        "After initialization it does not change the existing admin password; change it in Console instead.",
    ],
}

KEY_NOTES: dict[str, str] = {
    "SECRET_KEY": "Confirms the hosted form/QA token signing key; >=16 chars, non-default",
    "SNAPSHOT_ENCRYPTION_KEY": "Confirms the tenant snapshot at-rest encryption key",
    "API_ENCRYPTION_KEY": "Confirms the API envelope encryption key",
    "BOOTSTRAP_ADMIN_PASSWORD": "Confirms the bootstrap admin password policy",
}


def parse_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise ValueError(f"env file not found: {path}")
    values: dict[str, str] = {}
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            raise ValueError(f"malformed env line {lineno} (expected KEY=VALUE)")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not ENV_KEY_RE.fullmatch(key):
            raise ValueError(f"invalid env variable name at line {lineno}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


def _is_placeholder(value: str) -> bool:
    return any(marker in value for marker in PLACEHOLDER_MARKERS)


def _truthy(value: str) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def validate_config(env: dict[str, str]) -> dict[str, Any]:
    checks: list[dict[str, str]] = []

    def add(key: str, status: str, detail: str) -> None:
        checks.append({"key": key, "status": status, "detail": detail})

    secret = env.get("SECRET_KEY", "")
    if not secret:
        add("SECRET_KEY", "error", "missing; production requires a strong random value (>=16 chars)")
    elif _is_placeholder(secret):
        add("SECRET_KEY", "error", "placeholder value must be replaced")
    elif secret in DEFAULT_INSECURE_SECRETS or len(secret) < MIN_SECRET_LENGTH:
        add("SECRET_KEY", "error", f"weak value; requires >=16 chars and non-default (length={len(secret)})")
    else:
        add("SECRET_KEY", "ok", f"configured (length={len(secret)})")

    password = env.get("BOOTSTRAP_ADMIN_PASSWORD", "")
    if not password:
        add("BOOTSTRAP_ADMIN_PASSWORD", "error", "missing; required on first bootstrap")
    elif _is_placeholder(password):
        add("BOOTSTRAP_ADMIN_PASSWORD", "error", "placeholder value must be replaced")
    elif (
        password in DEFAULT_INSECURE_PASSWORDS
        or len(password) < MIN_PASSWORD_LENGTH
        or not password.strip()
        or password.isdigit()
    ):
        add(
            "BOOTSTRAP_ADMIN_PASSWORD", "error",
            f"weak value; requires >=8 chars, non-default and not all digits (length={len(password)})",
        )
    else:
        add("BOOTSTRAP_ADMIN_PASSWORD", "ok", f"configured (length={len(password)})")

    database_url = env.get("DATABASE_URL", "")
    if not database_url:
        add("DATABASE_URL", "error", "missing; expected a PostgreSQL connection URL")
    elif _is_placeholder(database_url):
        add("DATABASE_URL", "error", "contains REPLACE_ME placeholder; replace credentials")
    elif database_url.startswith(("postgresql+psycopg://", "postgresql://")):
        add("DATABASE_URL", "ok", "PostgreSQL URL configured (value hidden)")
    else:
        add("DATABASE_URL", "warn", "non-PostgreSQL URL; production baseline expects PostgreSQL")

    backup_enabled = env.get("BACKUP_ENABLED", "true").strip().lower() not in ("false", "0", "no", "off")
    try:
        backup_interval = float(env.get("BACKUP_INTERVAL_SECONDS", "86400"))
    except ValueError:
        backup_interval = 86400.0
    snapshot = env.get("SNAPSHOT_ENCRYPTION_KEY", "")
    if not (backup_enabled and backup_interval > 0):
        add("SNAPSHOT_ENCRYPTION_KEY", "skipped", "automatic backups disabled")
    elif not snapshot:
        add("SNAPSHOT_ENCRYPTION_KEY", "error", "required while automatic backups are enabled")
    elif _is_placeholder(snapshot):
        add("SNAPSHOT_ENCRYPTION_KEY", "error", "placeholder value must be replaced")
    elif len(snapshot) < MIN_SECRET_LENGTH:
        add("SNAPSHOT_ENCRYPTION_KEY", "warn", f"configured but short (length={len(snapshot)}); >=16 recommended")
    else:
        add("SNAPSHOT_ENCRYPTION_KEY", "ok", f"configured (length={len(snapshot)})")

    api_enabled = _truthy(env.get("API_ENCRYPTION_ENABLED", "false"))
    api_key = env.get("API_ENCRYPTION_KEY", "")
    if api_enabled:
        if not api_key:
            add("API_ENCRYPTION_KEY", "error", "required while API_ENCRYPTION_ENABLED=true")
        elif _is_placeholder(api_key):
            add("API_ENCRYPTION_KEY", "error", "placeholder value must be replaced")
        elif len(api_key) < MIN_SECRET_LENGTH:
            add("API_ENCRYPTION_KEY", "warn", f"configured but short (length={len(api_key)}); >=16 recommended")
        else:
            add("API_ENCRYPTION_KEY", "ok", f"configured (length={len(api_key)})")
    elif api_key and _is_placeholder(api_key):
        add("API_ENCRYPTION_KEY", "warn", "placeholder present; replace or remove (unused while encryption disabled)")
    else:
        add("API_ENCRYPTION_KEY", "skipped", "API_ENCRYPTION_ENABLED is false")

    redis_url = env.get("REDIS_URL", "")
    if not redis_url:
        add("REDIS_URL", "skipped", "empty; in-process cache/rate-limit backend will be used")
    elif _is_placeholder(redis_url):
        add("REDIS_URL", "error", "contains REPLACE_ME placeholder; replace credentials or remove")
    else:
        add("REDIS_URL", "ok", "configured (value hidden)")

    if secret and snapshot and secret == snapshot and not _is_placeholder(secret):
        add("KEY_SEPARATION", "warn", "SECRET_KEY and SNAPSHOT_ENCRYPTION_KEY must be distinct keys")

    errors = sum(1 for item in checks if item["status"] == "error")
    warnings = sum(1 for item in checks if item["status"] == "warn")
    return {"ok": errors == 0, "errors": errors, "warnings": warnings, "checks": checks}


def generate_secret_value(key: str) -> str:
    if key == "BOOTSTRAP_ADMIN_PASSWORD":
        return secrets.token_urlsafe(24)
    return secrets.token_urlsafe(32)


def build_plan(namespace: str, secret_name: str, deployment: str, keys: list[str]) -> dict[str, Any]:
    generated: list[dict[str, Any]] = []
    for key in keys:
        value = generate_secret_value(key)
        # Discard value immediately: only length/redacted metadata leaves this function.
        generated.append({"key": key, "length": len(value), "value": "<REDACTED-NEW-VALUE>"})
        del value
    patch_payload = {"stringData": {key: "<REDACTED-NEW-VALUE>" for key in keys}}
    patch_cmd = [
        "kubectl", "-n", namespace, "patch", "secret", secret_name,
        "--type=merge", "--dry-run=server", "-p", json.dumps(patch_payload, separators=(",", ":")),
    ]
    steps = [
        {
            "step": "backup_old_keys",
            "detail": "Export current Secret to the offline secret manager/vault; record key names only.",
        },
        {
            "step": "generate_new_values",
            "keys": generated,
            "detail": "Generate fresh random values locally and store them in the secret manager; "
                      "never paste values into tickets, logs, or shell history.",
        },
        {
            "step": "server_dry_run",
            "detail": "Substitute real generated values only in a controlled terminal and run:",
            "command": " ".join(patch_cmd),
        },
        {
            "step": "apply_in_window",
            "detail": "Patch the Secret during a low-traffic window, then restart the Deployment "
                      "for a rolling replacement (maxUnavailable: 0).",
            "commands": [
                f"kubectl -n {namespace} rollout restart deployment/{deployment}",
                f"kubectl -n {namespace} rollout status deployment/{deployment}",
            ],
        },
        {
            "step": "verify",
            "detail": "Verify GET /healthz (status=ok), GET /metrics (aiis_up=1), login and form flows, "
                      "then run a backup/restore drill before retiring the old keys.",
        },
        {
            "step": "rollback",
            "detail": "If verification fails, restore the previous Secret version and rollout restart again.",
        },
    ]
    return {
        "namespace": namespace,
        "secret": secret_name,
        "deployment": deployment,
        "keys": list(keys),
        "generated": generated,
        "patch_dry_run": patch_cmd,
        "steps": steps,
        "compatibility_notes": {key: list(COMPATIBILITY_NOTES.get(key, [])) for key in keys},
        "safety": {
            "mutates_cluster": False,
            "prints_secret_values": False,
            "note": "This plan contains placeholder <REDACTED-NEW-VALUE> only; generated values are discarded.",
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rotate_secrets.py",
        description="Validate secret configuration and plan zero/low-downtime secret rotation (never prints values)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    validate_cmd = sub.add_parser("validate", help="Check secret configuration strength/placeholders (no value output)")
    validate_cmd.add_argument("--env-file", default=None, help="Read KEY=VALUE from this file instead of process env")
    validate_cmd.add_argument("--json", action="store_true", help="Print JSON report")

    plan_cmd = sub.add_parser("plan", help="Generate rotation steps, compatibility notes and redacted patch dry-run")
    plan_cmd.add_argument("--namespace", default="ai-industry-saas", help="Kubernetes namespace")
    plan_cmd.add_argument("--secret", default="ai-industry-saas-secrets", help="Kubernetes Secret name")
    plan_cmd.add_argument("--deployment", default="ai-industry-saas", help="Deployment to restart after rotation")
    plan_cmd.add_argument(
        "--key", action="append", choices=ROTATION_KEYS, default=None,
        help="Key to rotate (repeatable; default SECRET_KEY + SNAPSHOT_ENCRYPTION_KEY)",
    )
    plan_cmd.add_argument("--json", action="store_true", help="Print JSON plan")
    return parser


def _validate_name(value: str, flag: str) -> None:
    if not NAME_RE.fullmatch(value) or len(value) > 63:
        raise ValueError(f"{flag} must be a valid Kubernetes DNS label")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "validate":
        try:
            env = parse_env_file(Path(args.env_file)) if args.env_file else dict(os.environ)
        except ValueError as exc:
            parser.error(str(exc))
        result = validate_config(env)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            for check in result["checks"]:
                print(f"[{check['status']}] {check['key']}: {check['detail']}")
            print(
                f"result: {'ok' if result['ok'] else 'failed'} "
                f"(errors={result['errors']}, warnings={result['warnings']})"
            )
        return 0 if result["ok"] else 1

    try:
        _validate_name(args.namespace, "--namespace")
        _validate_name(args.secret, "--secret")
        _validate_name(args.deployment, "--deployment")
    except ValueError as exc:
        parser.error(str(exc))
    keys = list(dict.fromkeys(args.key or DEFAULT_PLAN_KEYS))
    plan = build_plan(args.namespace, args.secret, args.deployment, keys)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    else:
        print(f"rotation plan: secret={args.secret} namespace={args.namespace} keys={','.join(keys)}")
        for item in plan["steps"]:
            print(f"- {item['step']}: {item['detail']}")
            for command in item.get("commands", []):
                print(f"    {command}")
            if item.get("command"):
                print(f"    {item['command']}")
        for key, notes in plan["compatibility_notes"].items():
            print(f"compatibility[{key}]:")
            for note in notes:
                print(f"  - {note}")
        print("safety: read-only plan; no cluster mutation; values are <REDACTED-NEW-VALUE>")
    return 0


if __name__ == "__main__":
    sys.exit(main())
