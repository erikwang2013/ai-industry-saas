# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Cluster-mutating blue-green actions: clone/update Deployment and roll back Service traffic."""
from __future__ import annotations

import json
import math
from typing import Any

from blue_green_core import Kubectl, KubectlError, _output


def clone_deployment(
    raw_json: str, color_key: str, color: str, name: str, image: str, replicas: int | None
) -> dict[str, Any]:
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise KubectlError(f"invalid source Deployment JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise KubectlError("source Deployment JSON is not an object")
    meta = data.setdefault("metadata", {})
    meta["name"] = name
    for field in (
        "resourceVersion", "uid", "creationTimestamp", "generation", "managedFields",
        "selfLink", "ownerReferences",
    ):
        meta.pop(field, None)
    labels = dict(meta.get("labels") or {})
    labels[color_key] = color
    meta["labels"] = labels
    annotations = dict(meta.get("annotations") or {})
    annotations.pop("kubectl.kubernetes.io/last-applied-configuration", None)
    if annotations:
        meta["annotations"] = annotations
    else:
        meta.pop("annotations", None)
    spec = data.setdefault("spec", {})
    selector = spec.setdefault("selector", {})
    match_labels = dict(selector.get("matchLabels") or {})
    match_labels[color_key] = color
    selector["matchLabels"] = match_labels
    template = spec.setdefault("template", {})
    template_meta = template.setdefault("metadata", {})
    template_labels = dict(template_meta.get("labels") or {})
    template_labels[color_key] = color
    template_meta["labels"] = template_labels
    containers = (template.get("spec") or {}).get("containers") or []
    matched = [c for c in containers if c.get("name") == "api"]
    if not matched:
        raise KubectlError("source Deployment has no container named 'api'")
    matched[0]["image"] = image
    if replicas is not None:
        spec["replicas"] = replicas
    data.pop("status", None)
    return data


def deploy_target(
    kubectl: Kubectl, args: Any, image: str, current: str, target: str
) -> dict[str, Any]:
    target_deploy = f"{args.service}-{target}"
    source_deploy = f"{args.service}-{current}"
    evidence: dict[str, Any] = {"target_deployment": target_deploy, "image": image}
    probe = kubectl.run(["get", "deployment", target_deploy, "-o", "json"], check=False)
    if probe.returncode == 0:
        evidence["created"] = False
        proc = kubectl.run(["set", "image", f"deployment/{target_deploy}", f"api={image}"])
        evidence["set_image"] = _output(proc)
        if args.replicas is not None:
            proc = kubectl.run([
                "scale", f"deployment/{target_deploy}", f"--replicas={args.replicas}",
            ])
            evidence["scale"] = _output(proc)
    else:
        src = kubectl.run(["get", "deployment", source_deploy, "-o", "json"], check=False)
        if src.returncode != 0:
            raise KubectlError(
                f"deployment/{target_deploy} not found and cannot clone from "
                f"deployment/{source_deploy}: {_output(src)}"
            )
        data = clone_deployment(src.stdout, args.color_key, target, target_deploy, image, args.replicas)
        proc = kubectl.run(["apply", "-f", "-"], input_data=json.dumps(data))
        evidence.update({
            "created": True,
            "cloned_from": source_deploy,
            "apply": _output(proc),
        })
    rollout_seconds = max(1, int(math.ceil(args.timeout)))
    proc = kubectl.run(
        ["rollout", "status", f"deployment/{target_deploy}", f"--timeout={rollout_seconds}s"],
        timeout=args.timeout + 15.0,
    )
    evidence["rollout_timeout_seconds"] = rollout_seconds
    evidence["rollout"] = _output(proc)
    # rollout status succeeds for a 0-replica target; verify a ready pod exists
    # before any traffic is switched to it.
    ready = kubectl.run(["get", "deployment", target_deploy, "-o", "json"], check=False)
    if ready.returncode != 0:
        raise KubectlError(f"cannot verify target deployment {target_deploy}: {_output(ready)}")
    try:
        doc = json.loads(ready.stdout)
        desired = int((doc.get("spec") or {}).get("replicas", 1))
        ready_replicas = int((doc.get("status") or {}).get("readyReplicas") or 0)
    except (ValueError, TypeError, AttributeError):
        desired, ready_replicas = 0, 0
    evidence["desired_replicas"] = desired
    evidence["ready_replicas"] = ready_replicas
    if desired < 1 or ready_replicas < 1:
        raise KubectlError(
            f"target deployment {target_deploy} has no ready replicas "
            f"(desired={desired}, ready={ready_replicas})"
        )
    return evidence


def perform_rollback(
    kubectl: Kubectl,
    args: Any,
    rollback_color: str,
    rollback_image: str | None,
) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "attempted": True,
        "ok": False,
        "color": rollback_color,
        "errors": [],
    }
    try:
        patch = {"spec": {"selector": {args.color_key: rollback_color}}}
        proc = kubectl.run([
            "patch", "service", args.service, "--type=merge", "-p", json.dumps(patch),
        ])
        evidence["service_patch"] = _output(proc)
        evidence["service_selector_patch"] = patch
        if rollback_image:
            rollback_deploy = f"{args.service}-{rollback_color}"
            proc = kubectl.run([
                "set", "image", f"deployment/{rollback_deploy}", f"api={rollback_image}",
            ])
            evidence["rollback_image"] = rollback_image
            evidence["set_image"] = _output(proc)
            rollout_seconds = max(1, int(math.ceil(args.timeout)))
            proc = kubectl.run(
                ["rollout", "status", f"deployment/{rollback_deploy}", f"--timeout={rollout_seconds}s"],
                timeout=args.timeout + 15.0,
            )
            evidence["rollout"] = _output(proc)
        evidence["ok"] = True
    except Exception as exc:  # noqa: BLE001 - rollback must report every failure as evidence
        evidence["errors"].append(f"{type(exc).__name__}: {exc}")
    return evidence
