# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Kubectl/HTTP/metrics primitives shared by the blue-green deployment tooling."""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

COLORS = ("blue", "green")
DEFAULT_COLOR_KEY = "aiis.io/color"
NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
LABEL_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
MAX_OUTPUT = 2000


class KubectlError(RuntimeError):
    """kubectl invocation failed."""


class ProbeError(RuntimeError):
    """Health/metrics/smoke probe failed."""

    def __init__(self, message: str, evidence: dict[str, Any] | None = None):
        super().__init__(message)
        self.evidence = evidence or {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _output(proc: subprocess.CompletedProcess[str]) -> str:
    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return text[-MAX_OUTPUT:]


def _truncate(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= MAX_OUTPUT else value[:MAX_OUTPUT] + "...(truncated)"
    if isinstance(value, dict):
        return {str(k): _truncate(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_truncate(v) for v in value]
    return value


def opposite_color(color: str) -> str:
    return "green" if color == "blue" else "blue"


def resolve_image(image: str, tag: str | None) -> str:
    """Validate a container image reference; with --tag, require/override its tag."""
    if not image or not IMAGE_RE.fullmatch(image):
        raise ValueError("invalid --image reference (whitespace or unsupported characters)")
    if tag:
        if not TAG_RE.fullmatch(tag):
            raise ValueError("invalid --tag value")
        if "@" in image:
            raise ValueError("--tag cannot be combined with a digest image reference")
        last = image.rsplit("/", 1)[-1]
        repo = image.rsplit(":", 1)[0] if ":" in last else image
        return f"{repo}:{tag}"
    if "@" in image:
        name, _, digest = image.rpartition("@")
        if not name or not DIGEST_RE.fullmatch(digest):
            raise ValueError("invalid image digest (expected sha256:<64 lowercase hex>)")
        return image
    last = image.rsplit("/", 1)[-1]
    if ":" not in last:
        raise ValueError("--image requires a tag, a digest, or --tag")
    tag_part = last.rsplit(":", 1)[1]
    if not TAG_RE.fullmatch(tag_part):
        raise ValueError("invalid image tag in --image")
    return image


def validate_http_url(value: str, flag: str) -> str:
    if not value or any(ch.isspace() for ch in value):
        raise ValueError(f"{flag} must be an http(s) URL without whitespace")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{flag} must be an http(s) URL with a host")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{flag} must not contain a query string or fragment")
    return value


class Kubectl:
    def __init__(self, binary: str, namespace: str, timeout: float):
        self.binary = binary
        self.namespace = namespace
        self.timeout = timeout

    def run(
        self,
        args: list[str],
        *,
        input_data: str | None = None,
        timeout: float | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self.binary, "-n", self.namespace, *args]
        effective_timeout = timeout if timeout is not None else max(30.0, self.timeout)
        try:
            proc = subprocess.run(
                cmd, input=input_data, capture_output=True, text=True, timeout=effective_timeout,
            )
        except FileNotFoundError as exc:
            raise KubectlError(f"kubectl executable not found: {self.binary}") from exc
        except subprocess.TimeoutExpired as exc:
            raise KubectlError(
                f"kubectl timed out after {effective_timeout}s: {shlex.join(cmd)}"
            ) from exc
        if check and proc.returncode != 0:
            detail = _output(proc) or f"exit code {proc.returncode}"
            raise KubectlError(f"{shlex.join(args)} failed ({proc.returncode}): {detail}")
        return proc


def _http_get(url: str, timeout: float) -> tuple[int, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "aiis-blue-green/1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(65536).decode("utf-8", "replace")
            return int(response.status), body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(65536).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - best-effort error body
            body = ""
        return int(exc.code), body
    except Exception as exc:  # noqa: BLE001 - network/timeout boundary
        raise ProbeError(
            f"GET {url} failed: {type(exc).__name__}: {exc}", {"url": url, "error": str(exc)},
        ) from exc


def parse_metrics(text: str) -> dict[str, float]:
    values: dict[str, float] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0].split("{", 1)[0]
        try:
            value = float(parts[-1])
        except ValueError:
            continue
        values[name] = values.get(name, 0.0) + value
    return values


def _summarize_metrics(metrics: dict[str, float]) -> tuple[dict[str, Any], float]:
    if "aiis_http_server_errors_total" in metrics:
        errors = float(metrics.get("aiis_http_server_errors_total", 0.0))
    else:
        errors = float(metrics.get("aiis_http_errors_total", 0.0))
    requests = float(metrics.get("aiis_http_requests_total", 0.0))
    if requests > 0:
        raw_rate = errors / requests
    else:
        raw_rate = 0.0 if errors == 0 else 1.0
    summary = {
        "aiis_up": metrics.get("aiis_up"),
        "aiis_http_requests_total": requests,
        "aiis_http_errors_total": metrics.get("aiis_http_errors_total", 0.0),
        "aiis_http_server_errors_total": errors,
        "error_rate": round(raw_rate, 6),
    }
    return summary, raw_rate


def evaluate_metrics(metrics: dict[str, float], max_error_rate: float) -> dict[str, Any]:
    summary, raw_rate = _summarize_metrics(metrics)
    if summary["aiis_up"] != 1.0:
        raise ValueError(f"aiis_up={summary['aiis_up']!r} (expected 1)")
    if raw_rate > max_error_rate:
        raise ValueError(f"HTTP error rate {raw_rate:.4f} exceeds threshold {max_error_rate:.4f}")
    return summary


def check_healthz(base_url: str, timeout: float) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/healthz"
    status, body = _http_get(url, timeout)
    evidence: dict[str, Any] = {"url": url, "status": status}
    if status != 200:
        evidence["body"] = body[:200]
        raise ProbeError(f"GET {url} returned HTTP {status}", evidence)
    payload: Any = None
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        payload = None
    if isinstance(payload, dict) and "status" in payload:
        app_status = str(payload.get("status"))
        evidence["app_status"] = app_status
        if app_status.lower() != "ok":
            raise ProbeError(f"healthz reported status={app_status!r}", evidence)
    else:
        evidence["app_status"] = "ok"
    return evidence


def check_metrics(base_url: str, timeout: float, max_error_rate: float) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/metrics"
    status, body = _http_get(url, timeout)
    evidence: dict[str, Any] = {"url": url, "status": status}
    if status != 200:
        evidence["body"] = body[:200]
        raise ProbeError(f"GET {url} returned HTTP {status}", evidence)
    metrics = parse_metrics(body)
    evidence.update(_summarize_metrics(metrics)[0])
    try:
        evidence.update(evaluate_metrics(metrics, max_error_rate))
    except ValueError as exc:
        evidence["error"] = str(exc)
        raise ProbeError(f"metrics unhealthy: {exc}", evidence) from exc
    return evidence


def check_smoke(base_url: str, path: str, timeout: float) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    status, body = _http_get(url, timeout)
    evidence: dict[str, Any] = {"url": url, "status": status}
    if not 200 <= status < 300:
        evidence["body"] = body[:200]
        raise ProbeError(f"smoke GET {url} returned HTTP {status}", evidence)
    return evidence


def probe_once(
    base_url: str, smoke_paths: list[str], timeout: float, max_error_rate: float
) -> dict[str, Any]:
    evidence: dict[str, Any] = {}
    try:
        evidence["healthz"] = check_healthz(base_url, timeout)
    except ProbeError as exc:
        evidence["healthz"] = exc.evidence or {"error": str(exc)}
        raise ProbeError(str(exc), evidence) from exc
    try:
        evidence["metrics"] = check_metrics(base_url, timeout, max_error_rate)
    except ProbeError as exc:
        evidence["metrics"] = exc.evidence or {"error": str(exc)}
        raise ProbeError(str(exc), evidence) from exc
    smoke: list[dict[str, Any]] = []
    errors: list[str] = []
    for path in smoke_paths:
        try:
            smoke.append(check_smoke(base_url, path, timeout))
        except ProbeError as exc:
            errors.append(str(exc))
            smoke.append(exc.evidence or {"error": str(exc)})
    evidence["smoke"] = smoke
    if errors:
        raise ProbeError("; ".join(errors), evidence)
    return evidence


def wait_until_ready(
    base_url: str,
    smoke_paths: list[str],
    timeout: float,
    interval: float,
    request_timeout: float,
    max_error_rate: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    attempts = 0
    last_error = ""
    last_evidence: dict[str, Any] = {}
    while True:
        attempts += 1
        remaining = max(0.05, deadline - time.monotonic())
        try:
            evidence = probe_once(
                base_url, smoke_paths, min(request_timeout, remaining), max_error_rate,
            )
            return {"attempts": attempts, **evidence}
        except ProbeError as exc:
            last_error = str(exc)
            last_evidence = exc.evidence
        now = time.monotonic()
        if now >= deadline:
            break
        time.sleep(min(interval, max(0.0, deadline - now)))
    raise ProbeError(
        f"target health check timed out after {timeout}s ({attempts} attempt(s)): {last_error}",
        {"attempts": attempts, "last_error": last_error, "last_evidence": last_evidence},
    )


def observe_service(
    base_url: str,
    smoke_paths: list[str],
    seconds: float,
    interval: float,
    request_timeout: float,
    max_error_rate: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.0, seconds)
    samples: list[dict[str, Any]] = []
    while True:
        remaining = max(0.05, deadline - time.monotonic()) if seconds > 0 else request_timeout
        try:
            evidence = probe_once(
                base_url, smoke_paths, min(request_timeout, remaining), max_error_rate,
            )
        except ProbeError as exc:
            raise ProbeError(
                f"post-switch observation failed: {exc}",
                {
                    "samples": samples,
                    "attempt": len(samples) + 1,
                    "last_evidence": exc.evidence,
                },
            ) from exc
        samples.append({"at": _now_iso(), "metrics": evidence.get("metrics")})
        now = time.monotonic()
        if seconds <= 0 or now >= deadline:
            break
        time.sleep(min(interval, max(0.0, deadline - now)))
    return {"attempts": len(samples), "samples": samples}


def read_service_selector(kubectl: Kubectl, service: str) -> dict[str, str]:
    proc = kubectl.run(["get", "service", service, "-o", "json"])
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise KubectlError(f"invalid Service JSON for {service}: {exc}") from exc
    selector = (data.get("spec") or {}).get("selector") or {}
    if not isinstance(selector, dict):
        raise KubectlError(f"unexpected Service selector shape for {service}")
    return {str(k): str(v) for k, v in selector.items()}


def resolve_colors_args(args: Any) -> tuple[str, str, str]:
    current = args.current_color or "blue"
    target = args.color or opposite_color(current)
    rollback = args.rollback_color or current
    if target == current:
        raise ValueError(f"target color {target!r} equals current color {current!r}")
    if rollback == target:
        raise ValueError(f"rollback color {rollback!r} must differ from target color {target!r}")
    return current, target, rollback


def resolve_colors_from_selector(
    args: Any, selector: dict[str, str]
) -> tuple[str, str, str, str]:
    selector_color = selector.get(args.color_key)
    if selector_color is not None and selector_color not in COLORS:
        raise ValueError(f"Service selector {args.color_key}={selector_color!r} is not blue/green")
    if args.current_color and selector_color and args.current_color != selector_color:
        raise ValueError(
            f"--current-color {args.current_color} does not match Service selector "
            f"{args.color_key}={selector_color}"
        )
    current = selector_color or args.current_color
    if not current:
        raise ValueError(
            f"Service selector has no {args.color_key}; pass --current-color or label the Service"
        )
    target = args.color or opposite_color(current)
    rollback = args.rollback_color or current
    if target == current:
        raise ValueError(f"target color {target!r} equals current color {current!r}")
    if rollback == target:
        raise ValueError(f"rollback color {rollback!r} must differ from target color {target!r}")
    source = "service" if selector_color else "argument"
    return current, target, rollback, source
