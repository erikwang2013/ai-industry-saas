"""Tests for scripts/deploy_blue_green.py: dry-run, success, failure rollback and validation."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from blue_green_testkit import (  # noqa: E402
    BG_SCRIPT,
    DOWN_METRICS,
    ERROR_METRICS,
    GOOD_METRICS,
    ROOT,
    _bg_run,
    _fake_kubectl,
    _health_server,
    _kubectl_calls,
    _patch_calls,
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_blue_green_script_executable_and_help():
    assert BG_SCRIPT.is_file()
    assert os.access(BG_SCRIPT, os.X_OK)
    text = _read(BG_SCRIPT)
    assert text.startswith("#!/usr/bin/env python3\n")
    assert "SPDX-License-Identifier: Apache-2.0" in "\n".join(text.splitlines()[:5])
    proc = subprocess.run(
        [sys.executable, str(BG_SCRIPT), "--help"], capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    for flag in ("--dry-run", "--namespace", "--service", "--image", "--tag", "--health-url",
                 "--timeout", "--rollback-color", "--rollback-image", "--max-error-rate"):
        assert flag in proc.stdout


def test_blue_green_dry_run_never_calls_cluster_or_network(tmp_path):
    report = tmp_path / "reports" / "dry-run.json"
    proc = _bg_run(
        "--dry-run", "--namespace", "test-ns", "--service", "ai-industry-saas",
        "--image", "ghcr.io/erikwang2013/ai-industry-saas", "--tag", "2.9.1",
        "--health-url", "http://127.0.0.1:9", "--report", str(report),
        "--kubectl", str(tmp_path / "does-not-exist"),
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["status"] == "dry_run"
    assert data["previous_color"] == "blue" and data["target_color"] == "green"
    assert data["rollback_color"] == "blue"
    assert data["rollback"]["attempted"] is False
    commands = json.dumps(data["plan"]["commands"])
    assert "patch service ai-industry-saas" in commands
    assert "aiis.io/color" in commands
    assert "green" in commands and "blue" in commands
    assert report.is_file()
    assert json.loads(report.read_text(encoding="utf-8"))["status"] == "dry_run"


def test_blue_green_dry_run_respects_current_color():
    proc = _bg_run(
        "--dry-run", "--service", "ai-industry-saas", "--image", "repo:1.0",
        "--current-color", "green", "--health-url", "http://127.0.0.1:9",
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["previous_color"] == "green"
    assert data["target_color"] == "blue"
    assert data["rollback_color"] == "green"


@pytest.mark.parametrize("extra,needle", [
    (["--namespace", "Bad_NS"], "namespace"),
    (["--service", "a" * 60], "too long"),
    (["--image", "ghcr.io/erikwang2013/ai-industry-saas"], "tag"),
    (["--image", "ghcr.io/erikwang2013/ai-industry-saas@sha256:abc"], "digest"),
    (["--timeout", "0"], "timeout"),
    (["--observe-seconds", "-1"], "observe-seconds"),
    (["--max-error-rate", "1.5"], "max-error-rate"),
    (["--health-url", "ftp://example.com"], "health-url"),
    (["--smoke-path", "no-slash"], "smoke-path"),
    (["--color", "purple"], "invalid choice"),
    (["--color", "blue", "--current-color", "blue"], "equals current"),
    (["--rollback-color", "green", "--color", "green"], "rollback"),
    (["--replicas", "0"], "replicas"),
])
def test_blue_green_argument_validation(extra, needle):
    base = [
        "--dry-run", "--service", "ai-industry-saas", "--image", "repo:1.0",
        "--health-url", "http://127.0.0.1:9",
    ]
    args = list(base)
    if "--namespace" in extra:
        args = list(base) + extra
    elif "--service" in extra:
        args = [arg for arg in base if arg not in ("--service", "ai-industry-saas")] + extra
    elif "--image" in extra:
        args = ["--dry-run", "--service", "ai-industry-saas", "--health-url", "http://127.0.0.1:9"] + extra
    else:
        args = list(base) + extra
    proc = _bg_run(*args)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert needle in proc.stderr, proc.stderr


def test_blue_green_success_existing_target_switches_service_and_reports(tmp_path):
    kubectl, log = _fake_kubectl(tmp_path)
    report = tmp_path / "report.json"
    with _health_server() as (base, state):
        proc = _bg_run(
            "--namespace", "test-ns", "--service", "ai-industry-saas",
            "--image", "ghcr.io/erikwang2013/ai-industry-saas:2.9.1",
            "--health-url", base, "--service-url", base, "--smoke-path", "/console/login",
            "--timeout", "5", "--interval", "0.05", "--observe-seconds", "0.1",
            "--request-timeout", "2", "--kubectl", str(kubectl), "--report", str(report),
            env={
                "FAKE_KUBECTL_LOG": str(log),
                "FAKE_TARGET_DEPLOY_EXISTS": "1",
                "FAKE_TARGET_DEPLOYMENT": "ai-industry-saas-green",
            },
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        data = json.loads(proc.stdout)
        assert data["status"] == "success"
        assert data["previous_color"] == "blue" and data["target_color"] == "green"
        assert data["rollback_color"] == "blue"
        assert data["traffic_switched"] is True
        assert data["rollback"]["attempted"] is False
        step_names = [step["name"] for step in data["steps"]]
        assert step_names == ["resolve_color", "deploy", "health_check", "switch_traffic", "observe"]
        assert all(step["ok"] for step in data["steps"])
        assert "/healthz" in state["hits"] and "/metrics" in state["hits"]
        assert "/console/login" in state["hits"]
        assert report.is_file()
        assert json.loads(report.read_text(encoding="utf-8"))["status"] == "success"

    calls = _kubectl_calls(log)
    argvs = [" ".join(call["argv"]) for call in calls]
    assert any("get service ai-industry-saas" in item for item in argvs)
    assert any("set image deployment/ai-industry-saas-green api=ghcr.io/erikwang2013/ai-industry-saas:2.9.1" in item
               for item in argvs)
    assert any("rollout status deployment/ai-industry-saas-green" in item for item in argvs)
    patches = _patch_calls(calls)
    assert len(patches) == 1
    assert json.loads(patches[0]) == {"spec": {"selector": {"aiis.io/color": "green"}}}


def test_blue_green_clones_missing_target_deployment(tmp_path):
    kubectl, log = _fake_kubectl(tmp_path)
    with _health_server() as (base, _state):
        proc = _bg_run(
            "--namespace", "test-ns", "--service", "ai-industry-saas",
            "--image", "ghcr.io/erikwang2013/ai-industry-saas", "--tag", "2.9.2",
            "--replicas", "3", "--health-url", base, "--service-url", base, "--timeout", "5", "--interval", "0.05",
            "--observe-seconds", "0.05", "--request-timeout", "2", "--kubectl", str(kubectl),
            env={
                "FAKE_KUBECTL_LOG": str(log),
                "FAKE_TARGET_DEPLOY_EXISTS": "0",
                "FAKE_TARGET_DEPLOYMENT": "ai-industry-saas-green",
            },
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        data = json.loads(proc.stdout)
        assert data["status"] == "success"
        deploy_step = next(step for step in data["steps"] if step["name"] == "deploy")
        assert deploy_step["evidence"]["created"] is True
        assert deploy_step["evidence"]["cloned_from"] == "ai-industry-saas-blue"

    calls = _kubectl_calls(log)
    apply_calls = [call for call in calls if "apply" in call["argv"]]
    assert len(apply_calls) == 1
    payload = json.loads(apply_calls[0]["stdin"])
    assert payload["metadata"]["name"] == "ai-industry-saas-green"
    assert "resourceVersion" not in payload["metadata"] and "uid" not in payload["metadata"]
    assert "last-applied-configuration" not in (payload["metadata"].get("annotations") or {})
    assert payload["metadata"]["labels"]["aiis.io/color"] == "green"
    assert payload["spec"]["selector"]["matchLabels"]["aiis.io/color"] == "green"
    assert payload["spec"]["template"]["metadata"]["labels"]["aiis.io/color"] == "green"
    containers = {c["name"]: c["image"] for c in payload["spec"]["template"]["spec"]["containers"]}
    assert containers["api"] == "ghcr.io/erikwang2013/ai-industry-saas:2.9.2"
    assert containers["sidecar"] == "busybox:1.36"
    assert payload["spec"]["replicas"] == 3
    assert "status" not in payload


def test_blue_green_health_failure_auto_rolls_back_with_evidence(tmp_path):
    kubectl, log = _fake_kubectl(tmp_path)
    report = tmp_path / "rollback.json"
    with _health_server(metrics=DOWN_METRICS) as (base, _state):
        started = time.monotonic()
        proc = _bg_run(
            "--namespace", "test-ns", "--service", "ai-industry-saas",
            "--image", "ghcr.io/erikwang2013/ai-industry-saas:2.9.1",
            "--rollback-image", "ghcr.io/erikwang2013/ai-industry-saas:2.9.0",
            "--health-url", base, "--service-url", base, "--timeout", "0.25", "--interval", "0.05",
            "--observe-seconds", "0.05", "--request-timeout", "0.5",
            "--kubectl", str(kubectl), "--report", str(report),
            env={
                "FAKE_KUBECTL_LOG": str(log),
                "FAKE_TARGET_DEPLOY_EXISTS": "1",
                "FAKE_TARGET_DEPLOYMENT": "ai-industry-saas-green",
            },
        )
        elapsed = time.monotonic() - started
    assert proc.returncode != 0
    assert elapsed < 5
    data = json.loads(proc.stdout)
    assert data["status"] == "rolled_back"
    assert data["failure_stage"] == "health_check"
    assert data["traffic_switched"] is False
    assert data["rollback"]["attempted"] is True and data["rollback"]["ok"] is True
    assert data["rollback"]["color"] == "blue"
    health_step = next(step for step in data["steps"] if step["name"] == "health_check")
    assert health_step["ok"] is False
    assert health_step["evidence"]["last_evidence"]["metrics"]["aiis_up"] == 0.0
    assert "aiis_up" in health_step["error"]
    assert health_step["error"]
    rollback_step = next(step for step in data["steps"] if step["name"] == "rollback")
    assert rollback_step["ok"] is True
    assert report.is_file()
    assert json.loads(report.read_text(encoding="utf-8"))["status"] == "rolled_back"
    assert "health_check" in proc.stderr

    calls = _kubectl_calls(log)
    patches = _patch_calls(calls)
    assert all(json.loads(patch) == {"spec": {"selector": {"aiis.io/color": "blue"}}}
               for patch in patches)
    argvs = [" ".join(call["argv"]) for call in calls]
    assert any("set image deployment/ai-industry-saas-blue api=ghcr.io/erikwang2013/ai-industry-saas:2.9.0" in item
               for item in argvs)


def test_blue_green_slow_startup_times_out_without_switching_traffic(tmp_path):
    kubectl, log = _fake_kubectl(tmp_path)
    with _health_server() as (base, state):
        state["health_provider"] = lambda: (503, {"status": "degraded"})
        started = time.monotonic()
        proc = _bg_run(
            "--namespace", "test-ns", "--service", "ai-industry-saas",
            "--image", "ghcr.io/erikwang2013/ai-industry-saas:2.9.1",
            "--health-url", base, "--service-url", base, "--timeout", "0.3", "--interval", "0.05",
            "--observe-seconds", "0.05", "--request-timeout", "0.5",
            "--kubectl", str(kubectl),
            env={
                "FAKE_KUBECTL_LOG": str(log),
                "FAKE_TARGET_DEPLOY_EXISTS": "1",
                "FAKE_TARGET_DEPLOYMENT": "ai-industry-saas-green",
            },
        )
        elapsed = time.monotonic() - started
    assert proc.returncode != 0
    assert elapsed < 5
    data = json.loads(proc.stdout)
    assert data["status"] == "rolled_back"
    assert data["failure_stage"] == "health_check"
    assert data["traffic_switched"] is False
    health_step = next(step for step in data["steps"] if step["name"] == "health_check")
    assert health_step["ok"] is False
    assert health_step["evidence"]["attempts"] >= 2
    assert health_step["evidence"]["last_evidence"]["healthz"]["status"] == 503
    calls = _kubectl_calls(log)
    patches = _patch_calls(calls)
    assert all(json.loads(patch) == {"spec": {"selector": {"aiis.io/color": "blue"}}}
               for patch in patches)
    assert not any("green" in patch for patch in patches)


def test_blue_green_retries_slow_startup_within_timeout(tmp_path):
    kubectl, log = _fake_kubectl(tmp_path)
    with _health_server() as (base, state):
        calls = {"n": 0}

        def provider():
            calls["n"] += 1
            if calls["n"] <= 2:
                return 503, {"status": "degraded"}
            return 200, {"status": "ok"}

        state["health_provider"] = provider
        proc = _bg_run(
            "--namespace", "test-ns", "--service", "ai-industry-saas",
            "--image", "ghcr.io/erikwang2013/ai-industry-saas:2.9.1",
            "--health-url", base, "--service-url", base, "--timeout", "3", "--interval", "0.03",
            "--observe-seconds", "0.05", "--request-timeout", "1",
            "--kubectl", str(kubectl),
            env={
                "FAKE_KUBECTL_LOG": str(log),
                "FAKE_TARGET_DEPLOY_EXISTS": "1",
                "FAKE_TARGET_DEPLOYMENT": "ai-industry-saas-green",
            },
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        data = json.loads(proc.stdout)
        assert data["status"] == "success"
        health_step = next(step for step in data["steps"] if step["name"] == "health_check")
        assert health_step["evidence"]["attempts"] >= 3


def test_blue_green_post_switch_error_rate_triggers_rollback(tmp_path):
    kubectl, log = _fake_kubectl(tmp_path)
    trigger = tmp_path / "switched.flag"
    report = tmp_path / "rollback-observe.json"

    def metrics_provider():
        return ERROR_METRICS if trigger.exists() else GOOD_METRICS

    with _health_server(metrics_provider=metrics_provider) as (base, _state):
        proc = _bg_run(
            "--namespace", "test-ns", "--service", "ai-industry-saas",
            "--image", "ghcr.io/erikwang2013/ai-industry-saas:2.9.1",
            "--health-url", base, "--service-url", base,
            "--timeout", "3", "--interval", "0.05", "--observe-seconds", "0.35",
            "--request-timeout", "1", "--max-error-rate", "0.05",
            "--kubectl", str(kubectl), "--report", str(report),
            env={
                "FAKE_KUBECTL_LOG": str(log),
                "FAKE_TARGET_DEPLOY_EXISTS": "1",
                "FAKE_TARGET_DEPLOYMENT": "ai-industry-saas-green",
                "FAKE_PATCH_TRIGGER": str(trigger),
            },
        )
    assert proc.returncode != 0
    data = json.loads(proc.stdout)
    assert data["status"] == "rolled_back"
    assert data["failure_stage"] == "observe"
    assert data["traffic_switched"] is True
    assert data["rollback"]["attempted"] is True and data["rollback"]["ok"] is True
    assert data["rollback"]["color"] == "blue"
    observe_step = next(step for step in data["steps"] if step["name"] == "observe")
    assert observe_step["ok"] is False
    last_metrics = observe_step["evidence"]["last_evidence"]["metrics"]
    assert last_metrics["error_rate"] > 0.05
    assert report.is_file()
    assert json.loads(report.read_text(encoding="utf-8"))["status"] == "rolled_back"

    calls = _kubectl_calls(log)
    patches = [json.loads(patch) for patch in _patch_calls(calls)]
    assert {"spec": {"selector": {"aiis.io/color": "green"}}} in patches
    assert {"spec": {"selector": {"aiis.io/color": "blue"}}} in patches
    assert patches[-1] == {"spec": {"selector": {"aiis.io/color": "blue"}}}
    switch_index = next(
        i for i, call in enumerate(calls)
        if "patch" in call["argv"] and "green" in call["argv"][-1]
    )
    rollback_index = next(
        i for i, call in enumerate(calls)
        if "patch" in call["argv"] and "blue" in call["argv"][-1]
    )
    assert switch_index < rollback_index


def test_blue_green_zero_ready_target_fails_before_switching_traffic(tmp_path):
    kubectl, log = _fake_kubectl(tmp_path)
    with _health_server() as (base, _state):
        proc = _bg_run(
            "--namespace", "test-ns", "--service", "ai-industry-saas",
            "--image", "ghcr.io/erikwang2013/ai-industry-saas:2.9.1",
            "--health-url", base, "--service-url", base, "--timeout", "1", "--interval", "0.05",
            "--observe-seconds", "0.05", "--request-timeout", "0.5",
            "--kubectl", str(kubectl),
            env={
                "FAKE_KUBECTL_LOG": str(log),
                "FAKE_TARGET_DEPLOY_EXISTS": "1",
                "FAKE_TARGET_DEPLOYMENT": "ai-industry-saas-green",
                "FAKE_TARGET_READY_REPLICAS": "0",
            },
        )
    assert proc.returncode != 0
    data = json.loads(proc.stdout)
    assert data["status"] in ("failed", "rolled_back")
    assert data["failure_stage"] == "deploy"
    assert data["traffic_switched"] is False
    deploy_step = next(step for step in data["steps"] if step["name"] == "deploy")
    assert deploy_step["ok"] is False
    assert "no ready replicas" in deploy_step["error"]
    calls = _kubectl_calls(log)
    for patch in _patch_calls(calls):
        assert json.loads(patch) == {"spec": {"selector": {"aiis.io/color": "blue"}}}
