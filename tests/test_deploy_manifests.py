"""Tests for Kubernetes deployment manifests, CI/release workflows and migration guard delivery."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
K8S = ROOT / "deploy" / "k8s"
WORKFLOWS = ROOT / ".github" / "workflows"


def _load_yaml(path: Path):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    # PyYAML 1.1 resolves the workflow key `on` to boolean True.
    if isinstance(data, dict) and True in data and "on" not in data:
        data["on"] = data.pop(True)
    return data


def _doc(filename: str) -> dict:
    return _load_yaml(K8S / filename)


def _workflow(name: str) -> dict:
    return _load_yaml(WORKFLOWS / name)


def _run_text(steps: list[dict]) -> str:
    return "\n".join(str(step.get("run", "")) for step in steps)


def _uses(steps: list[dict]) -> list[str]:
    return [str(step.get("uses", "")) for step in steps]


def test_k8s_yaml_all_parse_and_kustomization_references_valid():
    files = sorted(K8S.glob("*.yaml")) + sorted(K8S.glob("*.yml"))
    assert files
    docs = {}
    for path in files:
        doc = _load_yaml(path)
        assert isinstance(doc, dict), path
        assert "apiVersion" in doc and "kind" in doc, path
        docs[path.name] = doc
    kustomization = docs["kustomization.yaml"]
    assert kustomization["kind"] == "Kustomization"
    assert kustomization["resources"]
    for entry in kustomization["resources"]:
        assert (K8S / entry).is_file(), entry
        assert entry in docs, entry
    kinds = {doc["kind"] for name, doc in docs.items() if name != "kustomization.yaml"}
    assert {
        "Namespace", "ServiceAccount", "ConfigMap", "Secret", "PersistentVolumeClaim",
        "Deployment", "Service", "Ingress", "NetworkPolicy", "PodDisruptionBudget",
        "HorizontalPodAutoscaler", "Job",
    } <= kinds


def test_deployment_security_fields_probes_and_volumes():
    dep = _doc("deployment.yaml")
    pod_spec = dep["spec"]["template"]["spec"]
    pod_ctx = pod_spec["securityContext"]
    assert pod_ctx["runAsNonRoot"] is True
    assert pod_ctx["seccompProfile"]["type"] == "RuntimeDefault"
    assert pod_spec["serviceAccountName"] == _doc("serviceaccount.yaml")["metadata"]["name"]
    assert pod_spec["automountServiceAccountToken"] is False

    container = pod_spec["containers"][0]
    ctx = container["securityContext"]
    assert ctx["runAsNonRoot"] is True
    assert ctx["readOnlyRootFilesystem"] is True
    assert ctx["allowPrivilegeEscalation"] is False
    assert ctx["privileged"] is False
    assert "ALL" in ctx["capabilities"]["drop"]
    assert ctx["runAsUser"] != 0 and pod_ctx["runAsUser"] != 0

    ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert ports["http"] == 8000
    for probe in ("livenessProbe", "readinessProbe", "startupProbe"):
        http_get = container[probe]["httpGet"]
        assert http_get["path"] == ("/healthz" if probe == "readinessProbe" else "/livez")
        assert http_get["port"] in (8000, "http")

    resources = container["resources"]
    for section in ("requests", "limits"):
        assert resources[section]["cpu"] and resources[section]["memory"]

    env_from = container["envFrom"]
    assert any(
        item.get("configMapRef", {}).get("name") == _doc("configmap.yaml")["metadata"]["name"]
        for item in env_from
    )
    assert any(
        item.get("secretRef", {}).get("name") == _doc("secret.example.yaml")["metadata"]["name"]
        for item in env_from
    )
    env = {item["name"]: item.get("value") for item in container.get("env", [])}
    assert env["APP_ENV"] == "production"
    assert _doc("configmap.yaml")["data"]["APP_ENV"] == "production"

    volumes = {v["name"]: v for v in pod_spec["volumes"]}
    mounts = {m["mountPath"]: m["name"] for m in container["volumeMounts"]}
    assert "emptyDir" in volumes[mounts["/tmp"]]
    data_volume = volumes[mounts["/app/data"]]
    assert "emptyDir" in data_volume or "persistentVolumeClaim" in data_volume
    if "persistentVolumeClaim" in data_volume:
        pvc = _doc("pvc.yaml")
        assert data_volume["persistentVolumeClaim"]["claimName"] == pvc["metadata"]["name"]


def test_service_and_ingress_wire_container_port_8000():
    dep = _doc("deployment.yaml")
    labels = dep["spec"]["template"]["metadata"]["labels"]
    svc = _doc("service.yaml")
    for key, value in svc["spec"]["selector"].items():
        assert labels[key] == value
    port = svc["spec"]["ports"][0]
    assert svc["spec"]["type"] == "ClusterIP"
    assert port["port"] == 8000
    assert port["targetPort"] == 8000

    ingress = _doc("ingress.yaml")
    assert ingress["metadata"]["annotations"]
    assert ingress["spec"]["tls"]
    tls = ingress["spec"]["tls"][0]
    assert tls["secretName"] and tls["hosts"]
    rule = ingress["spec"]["rules"][0]
    backend = rule["http"]["paths"][0]["backend"]["service"]
    assert backend["name"] == svc["metadata"]["name"]
    assert backend["port"]["number"] == port["port"]


def test_configmap_and_secret_example_contain_no_real_secrets():
    config = _doc("configmap.yaml")
    data = config["data"]
    assert data["LOG_FORMAT"] == "json"
    assert data["LOG_LEVEL"]
    assert data["SCHEDULER_ENABLED"] == "true"
    assert data["SCHEDULER_INTERVAL_SECONDS"]
    sensitive_tokens = ("SECRET", "PASSWORD", "DATABASE_URL", "API_KEY")
    for key in data:
        assert not any(token in key.upper() for token in sensitive_tokens), key

    secret = _doc("secret.example.yaml")
    assert secret["kind"] == "Secret"
    assert secret["type"] == "Opaque"
    values = secret["stringData"]
    for key in ("SECRET_KEY", "BOOTSTRAP_ADMIN_PASSWORD", "DATABASE_URL", "SNAPSHOT_ENCRYPTION_KEY"):
        assert key in values
    for key, value in values.items():
        assert "REPLACE_ME" in value, f"{key} must be a placeholder value"
    assert "admin123456" not in str(values)


def test_networkpolicy_pdb_hpa_and_serviceaccount():
    sa = _doc("serviceaccount.yaml")
    assert sa["automountServiceAccountToken"] is False

    policy = _doc("networkpolicy.yaml")
    match_labels = policy["spec"]["podSelector"]["matchLabels"]
    assert match_labels["app.kubernetes.io/name"] == "ai-industry-saas"
    assert set(policy["spec"]["policyTypes"]) == {"Ingress", "Egress"}
    assert policy["spec"]["ingress"] and policy["spec"]["egress"]
    dns_ports = [
        port.get("port")
        for rule in policy["spec"]["egress"]
        for port in rule.get("ports", [])
    ]
    assert 53 in dns_ports

    pdb = _doc("pdb.yaml")
    assert pdb["apiVersion"] == "policy/v1"
    assert pdb["spec"].get("minAvailable", 0) >= 1

    hpa = _doc("hpa.yaml")
    assert hpa["apiVersion"] == "autoscaling/v2"
    ref = hpa["spec"]["scaleTargetRef"]
    assert ref["kind"] == "Deployment"
    assert ref["name"] == _doc("deployment.yaml")["metadata"]["name"]
    assert hpa["spec"]["minReplicas"] >= 2
    assert hpa["spec"]["maxReplicas"] > hpa["spec"]["minReplicas"]
    assert hpa["spec"]["metrics"]


def test_ci_workflow_keeps_existing_jobs_and_adds_security_gates():
    ci = _workflow("ci.yml")
    triggers = ci["on"]
    assert "push" in triggers and "pull_request" in triggers
    assert "main" in triggers["push"]["branches"]
    jobs = ci["jobs"]
    assert {"quality", "test", "docker", "security"} <= set(jobs)

    security_steps = jobs["security"]["steps"]
    runs = _run_text(security_steps)
    assert "pip install bandit pip-audit cyclonedx-bom" in runs
    assert "bandit -q -r app -ll" in runs
    assert "--skip-all" not in runs
    assert "pip-audit -r requirements.txt" in runs
    assert "cyclonedx-py requirements requirements.txt -o sbom/requirements.cdx.json" in runs
    uploads = [
        step for step in security_steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert uploads and uploads[0]["with"]["path"] == "sbom/requirements.cdx.json"

    docker_steps = jobs["docker"]["steps"]
    trivy = [
        step for step in docker_steps
        if str(step.get("uses", "")).startswith("aquasecurity/trivy-action@v0.36.0")
    ]
    assert len(trivy) == 1
    params = trivy[0]["with"]
    assert params["scan-type"] == "image"
    assert params["severity"] == "HIGH,CRITICAL"
    assert params["ignore-unfixed"] is True
    docker_uploads = [
        step for step in docker_steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert docker_uploads
    assert any("trivy" in str(step.get("with", {})).lower() for step in docker_uploads)


def test_release_workflow_triggers_permissions_and_steps():
    release = _workflow("release.yml")
    triggers = release["on"]
    assert "workflow_dispatch" in triggers
    assert "push" not in triggers
    assert "pull_request" not in triggers
    assert "tag" in triggers["workflow_dispatch"]["inputs"]

    assert release.get("permissions", {}).get("contents", "read") == "read"
    jobs = release["jobs"]
    assert {"prepare", "verify", "publish"} <= set(jobs)

    verify_runs = _run_text(jobs["verify"]["steps"])
    assert "pytest" in verify_runs
    assert "migration_guard.py check" in verify_runs
    assert "cyclonedx-py requirements requirements.txt -o sbom/requirements.cdx.json" in verify_runs
    assert "AIIS_TEST_DATABASE_URL" in (jobs["verify"].get("env") or {})
    assert "postgres" in (jobs["verify"].get("services") or {})
    verify_uses = _uses(jobs["verify"]["steps"])
    assert any(uses.startswith("actions/upload-artifact@") for uses in verify_uses)
    assert any(uses.startswith("azure/setup-helm@") for uses in verify_uses)

    publish = jobs["publish"]
    assert publish["permissions"]["contents"] == "write"
    assert publish["permissions"]["packages"] == "write"
    publish_steps = publish["steps"]
    publish_uses = _uses(publish_steps)
    assert any(uses.startswith("actions/download-artifact@") for uses in publish_uses)
    assert any(uses.startswith("docker/login-action@") for uses in publish_uses)
    assert any(uses.startswith("docker/build-push-action@") for uses in publish_uses)
    login = next(
        step for step in publish_steps
        if str(step.get("uses", "")).startswith("docker/login-action@")
    )
    assert login["with"]["registry"] == "ghcr.io"

    publish_runs = _run_text(publish_steps)
    assert "ghcr.io" in publish_runs
    assert "gh release create" in publish_runs
    assert "gh release upload" in publish_runs
    assert "sbom/requirements.cdx.json" in publish_runs
    assert "docker.io" not in publish_runs and "docker.io" not in "\n".join(publish_uses)


def test_migration_guard_script_executable_help_and_current_chain():
    script = ROOT / "scripts" / "migration_guard.py"
    assert script.is_file()
    assert os.access(script, os.X_OK)
    text = script.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env python3\n")
    assert "SPDX-License-Identifier: Apache-2.0" in "\n".join(text.splitlines()[:5])

    help_result = subprocess.run(
        [sys.executable, str(script), "--help"], capture_output=True, text=True, cwd=ROOT
    )
    assert help_result.returncode == 0
    assert "check" in help_result.stdout

    check = subprocess.run(
        [sys.executable, str(script), "check"], capture_output=True, text=True, cwd=ROOT
    )
    assert check.returncode == 0, check.stderr
    head = next(
        line.split(": ", 1)[1] for line in check.stdout.splitlines() if line.startswith("head: ")
    )
    assert head
    expected = subprocess.run(
        [sys.executable, str(script), "check", "--expected-head", head],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert expected.returncode == 0, expected.stderr
