#!/usr/bin/env python3
# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Blue-green deployment orchestrator with readiness/smoke/observation checks and automatic rollback.

Conventions:
- Active Service ``<service>`` selects pods by ``<color-key>`` (default ``aiis.io/color``) = blue|green.
- Slot Deployments are named ``<service>-<color>`` and run the app in container ``api``.
- The inactive color Deployment is updated in place (or cloned from the active slot if missing),
  verified via ``--health-url`` (target-color endpoint), then the Service selector is patched.
- Post-switch ``--service-url`` traffic is observed for health and HTTP error rate; any failure
  restores the rollback color, persists a JSON evidence report and exits non-zero.

Only the Python standard library is required; ``--dry-run`` never touches the cluster or network.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from blue_green_actions import deploy_target, perform_rollback  # noqa: E402
from blue_green_core import (  # noqa: E402
    COLORS,
    DEFAULT_COLOR_KEY,
    LABEL_KEY_RE,
    NAME_RE,
    Kubectl,
    KubectlError,
    ProbeError,
    _now_iso,
    _output,
    _truncate,
    observe_service,
    read_service_selector,
    resolve_colors_args,
    resolve_colors_from_selector,
    resolve_image,
    validate_http_url,
    wait_until_ready,
)

EXIT_OK = 0
EXIT_FAILED = 1


def build_plan(
    args: argparse.Namespace, image: str, current: str, target: str, rollback: str
) -> dict[str, Any]:
    target_deploy = f"{args.service}-{target}"
    rollback_deploy = f"{args.service}-{rollback}"
    prefix = ["kubectl", "-n", args.namespace]
    switch_patch = json.dumps({"spec": {"selector": {args.color_key: target}}})
    rollback_patch = json.dumps({"spec": {"selector": {args.color_key: rollback}}})
    rollout_seconds = max(1, int(math.ceil(args.timeout)))
    commands: list[dict[str, Any]] = [
        {
            "step": "resolve_color",
            "detail": f"dry-run assumes current={current}, target={target}, rollback={rollback}",
        },
        {
            "step": "deploy",
            "commands": [
                shlex.join([*prefix, "get", "deployment", target_deploy, "-o", "json"]),
                f"# if missing: clone deployment/{args.service}-{current} with image {image} and "
                f"{args.color_key}={target}",
                shlex.join([*prefix, "set", "image", f"deployment/{target_deploy}", f"api={image}"]),
            ],
        },
        {
            "step": "rollout_status",
            "commands": [
                shlex.join([
                    *prefix, "rollout", "status", f"deployment/{target_deploy}",
                    f"--timeout={rollout_seconds}s",
                ]),
            ],
        },
        {
            "step": "health_check",
            "detail": (
                f"GET {args.health_url.rstrip('/')}/healthz (200 + status=ok), "
                f"GET {args.health_url.rstrip('/')}/metrics (aiis_up=1, error_rate<={args.max_error_rate})"
            ),
            "smoke_paths": list(args.smoke_paths),
            "timeout_seconds": args.timeout,
        },
        {
            "step": "switch_traffic",
            "commands": [
                shlex.join([
                    *prefix, "patch", "service", args.service, "--type=merge", "-p", switch_patch,
                ]),
            ],
        },
        {
            "step": "observe",
            "detail": (
                f"observe {args.service_url or args.health_url} for {args.observe_seconds}s, "
                f"max_error_rate={args.max_error_rate}"
            ),
        },
        {
            "step": "rollback_on_failure",
            "commands": [
                shlex.join([
                    *prefix, "patch", "service", args.service, "--type=merge", "-p", rollback_patch,
                ]),
                *(
                    [shlex.join([
                        *prefix, "set", "image", f"deployment/{rollback_deploy}",
                        f"api={args.rollback_image}",
                    ])]
                    if args.rollback_image else []
                ),
                *(
                    [shlex.join([
                        *prefix, "rollout", "status", f"deployment/{rollback_deploy}",
                        f"--timeout={rollout_seconds}s",
                    ])]
                    if args.rollback_image else []
                ),
            ],
        },
    ]
    return {
        "previous_color": current,
        "target_color": target,
        "rollback_color": rollback,
        "image": image,
        "health_url": args.health_url,
        "service_url": args.service_url or args.health_url,
        "commands": commands,
    }


class Recorder:
    def __init__(self, report: dict[str, Any]):
        self.report = report

    def step(
        self,
        name: str,
        ok: bool,
        detail: str = "",
        evidence: dict[str, Any] | None = None,
        started: float | None = None,
        error: Exception | None = None,
    ) -> dict[str, Any]:
        item: dict[str, Any] = {
            "name": name,
            "ok": ok,
            "detail": detail,
            "at": _now_iso(),
        }
        if started is not None:
            item["duration_ms"] = int((time.monotonic() - started) * 1000)
        if evidence is not None:
            item["evidence"] = _truncate(evidence)
        if error is not None:
            item["error"] = str(error)
        self.report["steps"].append(item)
        return item


def emit_report(report: dict[str, Any], report_path: str | None) -> None:
    report["finished_at"] = report.get("finished_at") or _now_iso()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if report_path:
        path = Path(report_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(text + "\n", encoding="utf-8")
        os.replace(tmp, path)
    print(text)


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    try:
        if not NAME_RE.fullmatch(args.namespace) or len(args.namespace) > 63:
            raise ValueError("--namespace must be a valid Kubernetes DNS label")
        if not NAME_RE.fullmatch(args.service) or len(args.service) > 63:
            raise ValueError("--service must be a valid Kubernetes DNS label")
        if len(args.service) + 1 + max(len(c) for c in COLORS) > 63:
            raise ValueError("--service is too long for <service>-<color> Deployment names")
        if not args.color_key or not LABEL_KEY_RE.fullmatch(args.color_key) or len(args.color_key) > 253:
            raise ValueError("--color-key must be a valid Kubernetes label key")
        if args.timeout <= 0 or args.timeout > 86400:
            raise ValueError("--timeout must be > 0 and <= 86400 seconds")
        if args.interval <= 0:
            raise ValueError("--interval must be > 0")
        if args.request_timeout <= 0:
            raise ValueError("--request-timeout must be > 0")
        if args.observe_seconds <= 0:
            raise ValueError("--observe-seconds must be > 0")
        if not 0 <= args.max_error_rate <= 1:
            raise ValueError("--max-error-rate must be between 0 and 1")
        if args.replicas is not None and args.replicas < 1:
            raise ValueError("--replicas must be >= 1")
        if not args.kubectl or not args.kubectl.strip():
            raise ValueError("--kubectl must not be empty")
        for path in args.smoke_paths:
            if not path.startswith("/") or any(ch.isspace() for ch in path):
                raise ValueError("--smoke-path must start with '/' and contain no whitespace")
        validate_http_url(args.health_url, "--health-url")
        if args.service_url:
            validate_http_url(args.service_url, "--service-url")
        image = resolve_image(args.image, args.tag)
        args.rollback_image = resolve_image(args.rollback_image, None) if args.rollback_image else None
        if not args.dry_run and args.service_url is None:
            raise ValueError("--service-url is required for non-dry-run deploys (post-switch Service URL)")
        return image
    except ValueError as exc:
        parser.error(str(exc))
        raise AssertionError("unreachable")  # pragma: no cover - parser.error exits


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deploy_blue_green.py",
        description="Blue-green deploy for ai-industry-saas with health/smoke/error-rate checks and auto rollback",
    )
    parser.add_argument("--namespace", "-n", default="ai-industry-saas", help="Kubernetes namespace")
    parser.add_argument("--service", required=True, help="Active Service name (Deployments are <service>-<color>)")
    parser.add_argument("--image", required=True, help="New image repository or full reference")
    parser.add_argument("--tag", default=None, help="Image tag (overrides/extends --image)")
    parser.add_argument("--color", choices=COLORS, default=None, help="Target color (default: opposite current)")
    parser.add_argument("--current-color", choices=COLORS, default=None, help="Current active color")
    parser.add_argument("--rollback-color", choices=COLORS, default=None, help="Rollback color (default: current)")
    parser.add_argument("--rollback-image", default=None, help="Optional image to restore on rollback deployment")
    parser.add_argument("--color-key", default=DEFAULT_COLOR_KEY, help="Service selector / pod label key for color")
    parser.add_argument("--health-url", required=True, help="Target-color base URL for /healthz and /metrics")
    parser.add_argument("--service-url", default=None, help="Post-switch Service base URL (required unless --dry-run)")
    parser.add_argument(
        "--smoke-path", dest="smoke_paths", action="append", default=[],
        help="Extra HTTP smoke path (repeatable, 2xx)",
    )
    parser.add_argument("--timeout", type=float, default=300.0, help="Rollout/health wait timeout seconds")
    parser.add_argument("--interval", type=float, default=2.0, help="Poll interval seconds")
    parser.add_argument("--request-timeout", type=float, default=5.0, help="Per-request HTTP timeout seconds")
    parser.add_argument("--observe-seconds", type=float, default=10.0, help="Post-switch observation window seconds")
    parser.add_argument("--max-error-rate", type=float, default=0.05, help="Max HTTP error ratio (0..1)")
    parser.add_argument("--replicas", type=int, default=None, help="Optional replica count for target Deployment")
    parser.add_argument("--kubectl", default="kubectl", help="kubectl executable path")
    parser.add_argument("--dry-run", action="store_true", help="Validate and print plan/report without cluster calls")
    parser.add_argument("--report", default=None, help="Write JSON report to this path (atomic)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    image = validate_args(parser, args)

    report: dict[str, Any] = {
        "schema_version": 1,
        "tool": "deploy_blue_green.py",
        "started_at": _now_iso(),
        "finished_at": None,
        "dry_run": bool(args.dry_run),
        "namespace": args.namespace,
        "service": args.service,
        "color_key": args.color_key,
        "image": image,
        "rollback_image": args.rollback_image,
        "health_url": args.health_url,
        "service_url": args.service_url or args.health_url,
        "timeout": args.timeout,
        "interval": args.interval,
        "request_timeout": args.request_timeout,
        "observe_seconds": args.observe_seconds,
        "max_error_rate": args.max_error_rate,
        "smoke_paths": list(args.smoke_paths),
        "previous_color": None,
        "target_color": None,
        "rollback_color": None,
        "traffic_switched": False,
        "status": "failed",
        "failure_stage": None,
        "error": None,
        "steps": [],
        "rollback": {"attempted": False, "ok": False, "color": None},
    }
    recorder = Recorder(report)

    if args.dry_run:
        try:
            current, target, rollback = resolve_colors_args(args)
        except ValueError as exc:
            parser.error(str(exc))
        report["previous_color"] = current
        report["target_color"] = target
        report["rollback_color"] = rollback
        report["rollback"]["color"] = rollback
        report["status"] = "dry_run"
        report["plan"] = build_plan(args, image, current, target, rollback)
        recorder.step(
            "plan",
            True,
            f"dry-run plan for {args.service}-{current} -> {args.service}-{target} ({image})",
            report["plan"],
        )
        emit_report(report, args.report)
        return EXIT_OK

    kubectl = Kubectl(args.kubectl, args.namespace, args.timeout)

    def finish_failure(stage: str, exc: Exception) -> int:
        report["failure_stage"] = stage
        report["error"] = str(exc)
        started = time.monotonic()
        rollback_ev = perform_rollback(
            kubectl, args, str(report["rollback_color"]), args.rollback_image,
        )
        recorder.step(
            "rollback",
            bool(rollback_ev.get("ok")),
            f"restore Service selector to {report['rollback_color']}",
            rollback_ev,
            started,
            error=None if rollback_ev.get("ok") else RuntimeError("; ".join(rollback_ev["errors"])),
        )
        report["rollback"] = rollback_ev
        report["status"] = "rolled_back" if rollback_ev.get("ok") else "failed"
        emit_report(report, args.report)
        print(f"blue-green deployment failed at {stage}: {exc}", file=sys.stderr)
        return EXIT_FAILED

    started = time.monotonic()
    try:
        selector = read_service_selector(kubectl, args.service)
    except KubectlError as exc:
        recorder.step("resolve_color", False, "failed to read Service selector", {"error": str(exc)}, started, error=exc)
        report["failure_stage"] = "resolve_color"
        report["error"] = str(exc)
        emit_report(report, args.report)
        print(f"blue-green deployment failed at resolve_color: {exc}", file=sys.stderr)
        return EXIT_FAILED
    try:
        current, target, rollback, color_source = resolve_colors_from_selector(args, selector)
    except ValueError as exc:
        recorder.step("resolve_color", False, str(exc), {"selector": selector}, started, error=exc)
        report["failure_stage"] = "resolve_color"
        report["error"] = str(exc)
        emit_report(report, args.report)
        print(f"blue-green deployment failed at resolve_color: {exc}", file=sys.stderr)
        return EXIT_FAILED
    report["previous_color"] = current
    report["target_color"] = target
    report["rollback_color"] = rollback
    report["rollback"]["color"] = rollback
    recorder.step(
        "resolve_color",
        True,
        f"current={current} target={target} rollback={rollback}",
        {"selector": selector, "selector_color": selector.get(args.color_key), "color_source": color_source},
        started,
    )

    target_deploy = f"{args.service}-{target}"
    started = time.monotonic()
    try:
        evidence = deploy_target(kubectl, args, image, current, target)
        recorder.step("deploy", True, f"deployment/{target_deploy} updated to {image}", evidence, started)
    except KubectlError as exc:
        recorder.step("deploy", False, "deploy target color failed", {"error": str(exc)}, started, error=exc)
        return finish_failure("deploy", exc)

    started = time.monotonic()
    try:
        evidence = wait_until_ready(
            args.health_url, args.smoke_paths, args.timeout, args.interval,
            args.request_timeout, args.max_error_rate,
        )
        recorder.step(
            "health_check", True,
            f"target {target} healthy after {evidence['attempts']} attempt(s)", evidence, started,
        )
    except ProbeError as exc:
        recorder.step("health_check", False, "target color failed health check", exc.evidence, started, error=exc)
        return finish_failure("health_check", exc)

    switch_patch = {"spec": {"selector": {args.color_key: target}}}
    started = time.monotonic()
    try:
        proc = kubectl.run([
            "patch", "service", args.service, "--type=merge", "-p", json.dumps(switch_patch),
        ])
        report["traffic_switched"] = True
        recorder.step(
            "switch_traffic", True,
            f"Service {args.service} selector -> {args.color_key}={target}",
            {"patch": switch_patch, "output": _output(proc)}, started,
        )
    except KubectlError as exc:
        recorder.step(
            "switch_traffic", False, "Service selector patch failed",
            {"patch": switch_patch, "error": str(exc)}, started, error=exc,
        )
        return finish_failure("switch_traffic", exc)

    service_url = args.service_url or args.health_url
    started = time.monotonic()
    try:
        evidence = observe_service(
            service_url, args.smoke_paths, args.observe_seconds, args.interval,
            args.request_timeout, args.max_error_rate,
        )
        recorder.step(
            "observe", True,
            f"Service {service_url} healthy across {evidence['attempts']} sample(s)", evidence, started,
        )
    except ProbeError as exc:
        recorder.step("observe", False, "post-switch observation failed", exc.evidence, started, error=exc)
        return finish_failure("observe", exc)

    report["status"] = "success"
    emit_report(report, args.report)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
