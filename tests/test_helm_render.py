"""Optional Helm lint/template render tests (skipped when the helm binary is absent)."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CHART = ROOT / "deploy" / "helm" / "ai-industry-saas"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _helm_binary() -> str | None:
    candidate = os.environ.get("HELM_BIN") or shutil.which("helm")
    if candidate and Path(candidate).is_file():
        return candidate
    return None


@pytest.mark.skipif(_helm_binary() is None, reason="helm binary not available")
def test_helm_lint_and_template_render_key_fields(tmp_path):
    helm = _helm_binary()
    assert helm
    lint = subprocess.run([helm, "lint", str(CHART)], capture_output=True, text=True, timeout=120)
    assert lint.returncode == 0, lint.stdout + lint.stderr

    render = subprocess.run(
        [helm, "template", "test-release", str(CHART)], capture_output=True, text=True, timeout=120,
    )
    assert render.returncode == 0, render.stderr
    docs = [doc for doc in yaml.safe_load_all(render.stdout) if doc]
    kinds = {doc["kind"] for doc in docs}
    assert {"Deployment", "Service", "Ingress", "ConfigMap", "ServiceAccount",
            "PersistentVolumeClaim", "NetworkPolicy", "Job"} <= kinds
    assert "HorizontalPodAutoscaler" not in kinds
    assert "Secret" not in kinds
    assert "StatefulSet" not in kinds

    dep = next(doc for doc in docs if doc["kind"] == "Deployment")
    pod_spec = dep["spec"]["template"]["spec"]
    assert pod_spec["securityContext"]["runAsNonRoot"] is True
    assert pod_spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    assert pod_spec["automountServiceAccountToken"] is False
    assert pod_spec["terminationGracePeriodSeconds"] == 30
    container = pod_spec["containers"][0]
    assert container["image"] == "ghcr.io/erikwang2013/ai-industry-saas:2.12.0"
    ctx = container["securityContext"]
    assert ctx["runAsNonRoot"] is True and ctx["readOnlyRootFilesystem"] is True
    assert ctx["allowPrivilegeEscalation"] is False and ctx["privileged"] is False
    assert "ALL" in ctx["capabilities"]["drop"]
    for probe, path in (("startupProbe", "/livez"), ("livenessProbe", "/livez"),
                        ("readinessProbe", "/healthz")):
        assert container[probe]["httpGet"]["path"] == path
    for section in ("requests", "limits"):
        assert container["resources"][section]["cpu"] and container["resources"][section]["memory"]
    env = {item["name"]: item.get("value") for item in container["env"]}
    assert env["APP_ENV"] == "production"
    assert container["envFrom"][0]["configMapRef"]["name"].endswith("-config")
    assert container["envFrom"][1]["secretRef"]["name"].endswith("-secrets")
    mounts = {m["mountPath"]: m["name"] for m in container["volumeMounts"]}
    assert "/tmp" in mounts and "/app/data" in mounts

    svc = next(doc for doc in docs if doc["kind"] == "Service")
    template_labels = dep["spec"]["template"]["metadata"]["labels"]
    for key, value in svc["spec"]["selector"].items():
        assert template_labels[key] == value
    assert svc["spec"]["ports"][0]["port"] == 8000
    assert svc["spec"]["ports"][0]["targetPort"] == 8000

    ingress = next(doc for doc in docs if doc["kind"] == "Ingress")
    assert ingress["spec"]["tls"][0]["secretName"]
    assert ingress["spec"]["rules"][0]["host"] == "aiis.example.com"
    backend = ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
    assert backend["name"] == svc["metadata"]["name"]
    assert backend["port"]["number"] == 8000

    configmap = next(doc for doc in docs if doc["kind"] == "ConfigMap")
    assert configmap["data"]["APP_ENV"] == "production"
    assert configmap["data"]["LOG_FORMAT"] == "json"
    assert configmap["data"]["CONTROL_PLANE_BACKUP_ENABLED"] == "true"

    np = next(doc for doc in docs if doc["kind"] == "NetworkPolicy")
    assert set(np["spec"]["policyTypes"]) == {"Ingress", "Egress"}
    assert dep["spec"]["replicas"] == 1
    assert dep["spec"]["strategy"]["type"] == "Recreate"

    override_file = tmp_path / "override.yaml"
    override_file.write_text(yaml.safe_dump({
        "fullnameOverride": "ai-industry-saas",
        "image": {
            "repository": "ghcr.io/erikwang2013/ai-industry-saas",
            "tag": "2.9.0",
            "digest": "sha256:" + "b" * 64,
        },
        "secret": {"existingSecret": "external-secrets"},
        "database": {"builtin": {"enabled": True}},
        "redis": {"builtin": {"enabled": True}},
        "replicaCount": 2,
        "autoscaling": {"enabled": True},
        "podDisruptionBudget": {"enabled": True},
        "ingress": {
            "hosts": [{
                "host": "console.example.org",
                "paths": [{"path": "/api", "pathType": "Prefix"}],
            }],
            "tls": [{"secretName": "console-tls", "hosts": ["console.example.org"]}],
        },
        "config": {"PLATFORM_CALLBACK_BASE": "https://console.example.org"},
    }), encoding="utf-8")
    rendered = subprocess.run(
        [helm, "template", "rel", str(CHART), "-f", str(override_file)],
        capture_output=True, text=True, timeout=120,
    )
    assert rendered.returncode == 0, rendered.stderr
    docs = [doc for doc in yaml.safe_load_all(rendered.stdout) if doc]
    names = {(doc["kind"], doc["metadata"]["name"]) for doc in docs}
    assert ("StatefulSet", "ai-industry-saas-postgres") in names
    assert ("StatefulSet", "ai-industry-saas-redis") in names
    assert ("Service", "ai-industry-saas-postgres") in names
    assert ("Service", "ai-industry-saas-redis") in names
    assert ("NetworkPolicy", "ai-industry-saas-postgres") in names
    assert ("NetworkPolicy", "ai-industry-saas-redis") in names
    assert "Secret" not in {doc["kind"] for doc in docs}
    hpa_doc = next(doc for doc in docs if doc["kind"] == "HorizontalPodAutoscaler")
    assert hpa_doc["spec"]["minReplicas"] >= 2 and hpa_doc["spec"]["maxReplicas"] > hpa_doc["spec"]["minReplicas"]
    assert hpa_doc["spec"]["scaleTargetRef"]["name"] == "ai-industry-saas"
    pdb_doc = next(doc for doc in docs if doc["kind"] == "PodDisruptionBudget")
    assert pdb_doc["spec"]["minAvailable"] >= 1
    dep = next(doc for doc in docs if doc["kind"] == "Deployment")
    container = dep["spec"]["template"]["spec"]["containers"][0]
    assert container["image"].endswith("@" + "sha256:" + "b" * 64)
    assert container["envFrom"][1]["secretRef"]["name"] == "external-secrets"
    env = {item["name"]: item for item in container["env"]}
    assert "DATABASE_URL" in env and "REDIS_URL" in env
    assert "ai-industry-saas-postgres" in env["DATABASE_URL"]["value"]
    ingress = next(doc for doc in docs if doc["kind"] == "Ingress")
    assert ingress["spec"]["rules"][0]["host"] == "console.example.org"
    assert ingress["spec"]["rules"][0]["http"]["paths"][0]["path"] == "/api"

    secret_render = subprocess.run(
        [helm, "template", "rel", str(CHART), "--set", "secret.create=true"],
        capture_output=True, text=True, timeout=120,
    )
    assert secret_render.returncode == 0, secret_render.stderr
    secret_docs = [doc for doc in yaml.safe_load_all(secret_render.stdout) if doc and doc["kind"] == "Secret"]
    assert len(secret_docs) == 1
    secret_data = secret_docs[0]["stringData"]
    for key in ("SECRET_KEY", "BOOTSTRAP_ADMIN_PASSWORD", "DATABASE_URL",
                "SNAPSHOT_ENCRYPTION_KEY", "POSTGRES_PASSWORD", "REDIS_PASSWORD"):
        assert "REPLACE_ME" in secret_data[key]

    invalid_security = subprocess.run(
        [helm, "template", "rel", str(CHART), "--set", "securityContext.runAsNonRoot=false"],
        capture_output=True, text=True, timeout=120,
    )
    assert invalid_security.returncode != 0
    conflict = subprocess.run(
        [helm, "template", "rel", str(CHART), "--set", "secret.create=true",
         "--set", "secret.existingSecret=other"],
        capture_output=True, text=True, timeout=120,
    )
    assert conflict.returncode != 0
