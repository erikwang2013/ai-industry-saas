"""Tests for Helm chart structure, production-safe defaults, values schema and template wiring."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CHART = ROOT / "deploy" / "helm" / "ai-industry-saas"
TEMPLATES = CHART / "templates"

TEMPLATE_FILES = (
    "_helpers.tpl",
    "deployment.yaml",
    "service.yaml",
    "ingress.yaml",
    "configmap.yaml",
    "secret.yaml",
    "serviceaccount.yaml",
    "pvc.yaml",
    "networkpolicy.yaml",
    "networkpolicy-dependencies.yaml",
    "pdb.yaml",
    "hpa.yaml",
    "postgres.yaml",
    "redis.yaml",
    "NOTES.txt",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _values() -> dict:
    return yaml.safe_load(_read(CHART / "values.yaml"))


def _schema() -> dict:
    return json.loads(_read(CHART / "values.schema.json"))


def _template(name: str) -> str:
    return _read(TEMPLATES / name)


# ---------------------------------------------------------------------------
# Minimal JSON Schema (draft-07 subset used by values.schema.json)
# ---------------------------------------------------------------------------

def _type_ok(value, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _schema_errors(value, schema: dict, root: dict, path: str = "$") -> list[str]:
    errors: list[str] = []
    if "$ref" in schema:
        ref = schema["$ref"]
        assert ref.startswith("#/definitions/"), ref
        return _schema_errors(value, root["definitions"][ref.rsplit("/", 1)[-1]], root, path)
    if "oneOf" in schema:
        matches = sum(1 for sub in schema["oneOf"] if not _schema_errors(value, sub, root, path))
        if matches != 1:
            errors.append(f"{path}: oneOf matched {matches}")
        return errors
    if "not" in schema and not _schema_errors(value, schema["not"], root, path):
        errors.append(f"{path}: matched forbidden 'not' schema")
    if "if" in schema and not _schema_errors(value, schema["if"], root, path):
        if "then" in schema:
            errors.extend(_schema_errors(value, schema["then"], root, path))
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, item) for item in types):
            errors.append(f"{path}: expected {types}, got {type(value).__name__}")
            return errors
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: value not in enum")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above maximum")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            errors.append(f"{path}: not above exclusiveMinimum")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: shorter than minLength")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: longer than maxLength")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: does not match pattern")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: fewer than minItems")
        if "items" in schema:
            for index, item in enumerate(value):
                errors.extend(_schema_errors(item, schema["items"], root, f"{path}[{index}]"))
    if isinstance(value, dict):
        for required in schema.get("required", []):
            if required not in value:
                errors.append(f"{path}: missing required {required}")
        props = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in props:
                errors.extend(_schema_errors(item, props[key], root, f"{path}.{key}"))
            elif additional is False:
                errors.append(f"{path}.{key}: additional property not allowed")
            elif isinstance(additional, dict):
                errors.extend(_schema_errors(item, additional, root, f"{path}.{key}"))
    return errors


def test_chart_files_and_schema_validate_defaults_for_safe_production():
    assert (CHART / "Chart.yaml").is_file()
    assert (CHART / "values.yaml").is_file()
    assert (CHART / "values.schema.json").is_file()
    assert (CHART / "README.md").is_file()
    for name in TEMPLATE_FILES:
        assert (TEMPLATES / name).is_file(), name

    chart = yaml.safe_load(_read(CHART / "Chart.yaml"))
    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "ai-industry-saas"
    assert chart["type"] == "application"
    assert chart["version"]
    assert str(chart["appVersion"])

    schema = _schema()
    values = _values()
    assert _schema_errors(values, schema, schema) == []

    override = copy.deepcopy(values)
    override["image"]["digest"] = "sha256:" + "a" * 64
    override["secret"]["existingSecret"] = "external-secrets"
    override["secret"]["create"] = False
    override["database"]["builtin"]["enabled"] = True
    override["redis"]["builtin"]["enabled"] = True
    override["autoscaling"]["enabled"] = False
    override["persistence"]["enabled"] = False
    override["ingress"]["hosts"] = [{
        "host": "console.example.org",
        "paths": [
            {"path": "/api", "pathType": "Prefix"},
            {"path": "/", "pathType": "Prefix"},
        ],
    }]
    override["ingress"]["tls"] = [{"secretName": "console-tls", "hosts": ["console.example.org"]}]
    override["config"]["PLATFORM_CALLBACK_BASE"] = "https://console.example.org"
    override["config"]["FEATURE_AI_ENABLED"] = "true"
    assert _schema_errors(override, schema, schema) == []


@pytest.mark.parametrize("mutate", [
    lambda v: v["securityContext"].__setitem__("runAsNonRoot", False),
    lambda v: v["securityContext"].__setitem__("readOnlyRootFilesystem", False),
    lambda v: v["securityContext"].__setitem__("allowPrivilegeEscalation", True),
    lambda v: v["securityContext"]["capabilities"].__setitem__("drop", ["NET_RAW"]),
    lambda v: v["podSecurityContext"]["seccompProfile"].__setitem__("type", "Unconfined"),
    lambda v: v["serviceAccount"].__setitem__("automountServiceAccountToken", True),
    lambda v: v.__setitem__("replicaCount", 0),
    lambda v: v["ingress"].__setitem__("hosts", []),
    lambda v: (v["secret"].__setitem__("create", True), v["secret"].__setitem__("existingSecret", "x")),
    lambda v: v["image"].__setitem__("digest", "sha256:not-a-digest"),
    lambda v: v["persistence"].__setitem__("accessModes", ["InvalidMode"]),
    lambda v: v["autoscaling"].__setitem__("maxReplicas", "six"),
    lambda v: v.__setitem__("unknownTopLevel", True),
])
def test_values_schema_rejects_unsafe_or_invalid_values(mutate):
    schema = _schema()
    values = copy.deepcopy(_values())
    mutate(values)
    assert _schema_errors(values, schema, schema)


def test_values_defaults_are_production_safe():
    values = _values()
    assert values["replicaCount"] == 1
    assert values["image"]["repository"] == "ghcr.io/erikwang2013/ai-industry-saas"
    assert values["image"]["tag"] and values["image"]["digest"] == ""
    assert values["image"]["pullPolicy"] == "IfNotPresent"

    pod_ctx = values["podSecurityContext"]
    assert pod_ctx["runAsNonRoot"] is True
    assert pod_ctx["runAsUser"] != 0 and pod_ctx["runAsGroup"] != 0 and pod_ctx["fsGroup"] != 0
    assert pod_ctx["seccompProfile"]["type"] == "RuntimeDefault"

    ctx = values["securityContext"]
    assert ctx["runAsNonRoot"] is True
    assert ctx["readOnlyRootFilesystem"] is True
    assert ctx["allowPrivilegeEscalation"] is False
    assert ctx["privileged"] is False
    assert "ALL" in ctx["capabilities"]["drop"]
    assert ctx["runAsUser"] != 0

    assert values["terminationGracePeriodSeconds"] >= 30
    for probe in ("startup", "readiness", "liveness"):
        item = values["probes"][probe]
        assert item["path"] == ("/healthz" if probe == "readiness" else "/livez")
        for field in ("initialDelaySeconds", "periodSeconds", "timeoutSeconds", "failureThreshold"):
            assert item[field] >= 0
    for section in ("requests", "limits"):
        assert values["resources"][section]["cpu"]
        assert values["resources"][section]["memory"]

    assert values["service"]["type"] == "ClusterIP"
    assert values["service"]["port"] == 8000
    assert values["containerPort"] == 8000
    assert values["serviceAccount"]["automountServiceAccountToken"] is False

    ingress = values["ingress"]
    assert ingress["enabled"] is True
    assert ingress["className"] == "nginx"
    assert ingress["annotations"]["nginx.ingress.kubernetes.io/ssl-redirect"] == "true"
    assert ingress["annotations"]["nginx.ingress.kubernetes.io/force-ssl-redirect"] == "true"
    assert "cert-manager.io/cluster-issuer" in ingress["annotations"]
    assert ingress["hosts"] and ingress["hosts"][0]["host"]
    assert ingress["hosts"][0]["paths"][0]["path"] == "/"
    assert ingress["tls"] and ingress["tls"][0]["secretName"] and ingress["tls"][0]["hosts"]

    config = values["config"]
    assert config["APP_ENV"] == "production"
    assert config["LOG_FORMAT"] == "json"
    assert config["LOG_LEVEL"]
    assert config["SCHEDULER_ENABLED"] == "true"
    assert config["SCHEDULER_INTERVAL_SECONDS"]
    assert config["SCHEDULER_LOCK_TTL_SECONDS"]
    assert config["BACKUP_ENABLED"] == "true"
    assert config["SNAPSHOT_DIR"] == "/app/data/snapshots"
    assert config["CONTROL_PLANE_BACKUP_ENABLED"] == "true"
    assert config["CONTROL_PLANE_BACKUP_DIR"] == "/app/data/control-plane-backups"
    assert config["CONTROL_PLANE_BACKUP_RETENTION_DAYS"]
    assert config["RETENTION_ENABLED"] == "true"
    assert config["RATE_LIMIT_ENABLED"] == "true"
    assert config["API_ENCRYPTION_ENABLED"] == "false"
    assert config["PLATFORM_CALLBACK_BASE"].startswith("https://")
    for key in config:
        assert not any(token in key.upper() for token in ("SECRET", "PASSWORD", "DATABASE_URL", "API_KEY")), key

    secret = values["secret"]
    assert secret["create"] is False
    assert secret["existingSecret"] == ""
    for key in (
        "SECRET_KEY", "BOOTSTRAP_ADMIN_PASSWORD", "DATABASE_URL", "SNAPSHOT_ENCRYPTION_KEY",
        "API_ENCRYPTION_KEY", "REDIS_URL", "LLM_API_KEY", "POSTGRES_PASSWORD", "REDIS_PASSWORD",
    ):
        assert key in secret["stringData"], key
    for key, value in secret["stringData"].items():
        assert "REPLACE_ME" in value, key
    assert "admin123456" not in str(secret["stringData"])

    assert values["database"]["builtin"]["enabled"] is False
    assert values["redis"]["builtin"]["enabled"] is False
    assert values["persistence"]["enabled"] is True
    assert "ReadWriteOnce" in values["persistence"]["accessModes"]
    assert values["podDisruptionBudget"]["enabled"] is False
    assert values["podDisruptionBudget"]["minAvailable"] >= 1
    assert values["autoscaling"]["enabled"] is False
    assert values["autoscaling"]["minReplicas"] >= 2
    assert values["autoscaling"]["maxReplicas"] > values["autoscaling"]["minReplicas"]
    assert values["networkPolicy"]["enabled"] is True
    assert "ingress-nginx" in values["networkPolicy"]["ingressNamespaces"]
    assert "monitoring" in values["networkPolicy"]["monitoringNamespaces"]
    assert values["networkPolicy"]["dnsNamespace"] == "kube-system"
    assert values["strategy"]["type"] == "Recreate"


def test_templates_static_security_wiring_and_templating_balance():
    for name in TEMPLATE_FILES:
        text = _template(name)
        assert text.count("{{") == text.count("}}"), f"unbalanced braces in {name}"
        opens = len(re.findall(r"\{\{-?\s*(?:if|range|with|define|block)\b", text))
        ends = len(re.findall(r"\{\{-?\s*end\s*-?\}\}", text))
        assert opens == ends, f"unbalanced blocks in {name}: {opens} != {ends}"

    helpers = _template("_helpers.tpl")
    for marker in (
        "ai-industry-saas.fullname", "ai-industry-saas.selectorLabels", "ai-industry-saas.image",
        "@", ".Values.image.digest", "ai-industry-saas.secretName",
        "ai-industry-saas.configMapName", "ai-industry-saas.pvcName",
        "ai-industry-saas.serviceAccountName",
    ):
        assert marker in helpers, marker

    dep = _template("deployment.yaml")
    for marker in (
        "kind: Deployment", "replicas: {{ .Values.replicaCount }}",
        "automountServiceAccountToken: {{ .Values.serviceAccount.automountServiceAccountToken }}",
        "terminationGracePeriodSeconds: {{ .Values.terminationGracePeriodSeconds }}",
        "toYaml .Values.podSecurityContext", "toYaml .Values.securityContext",
        "startupProbe:", "readinessProbe:", "livenessProbe:",
        ".Values.probes.startup.path", ".Values.probes.readiness.path", ".Values.probes.liveness.path",
        "toYaml .Values.resources",
        "configMapRef:", "secretRef:", "name: {{ include \"ai-industry-saas.configMapName\" . }}",
        "name: {{ include \"ai-industry-saas.secretName\" . }}",
        "- name: APP_ENV", 'value: "production"',
        "mountPath: /tmp", "mountPath: /app/data",
        "emptyDir:", "persistentVolumeClaim:", "claimName: {{ include \"ai-industry-saas.pvcName\" . }}",
        "checksum/config", "secret.create and secret.existingSecret are mutually exclusive",
        "database.builtin.enabled", "redis.builtin.enabled",
        "key: POSTGRES_PASSWORD", "key: REDIS_PASSWORD",
    ):
        assert marker in dep, marker

    svc = _template("service.yaml")
    for marker in (
        "kind: Service", "type: {{ .Values.service.type }}",
        'include "ai-industry-saas.selectorLabels"', "port: {{ .Values.service.port }}",
        "targetPort: {{ .Values.containerPort }}",
    ):
        assert marker in svc, marker

    ingress = _template("ingress.yaml")
    for marker in (
        "if .Values.ingress.enabled", "kind: Ingress", "ingressClassName", "tls:",
        "range .Values.ingress.tls", "secretName", "range .Values.ingress.hosts",
        ".host | quote", "range .paths", "pathType", "number: {{ $.Values.service.port }}",
    ):
        assert marker in ingress, marker

    configmap = _template("configmap.yaml")
    assert "kind: ConfigMap" in configmap
    assert "range $key, $value := .Values.config" in configmap
    assert "$value | quote" in configmap

    secret = _template("secret.yaml")
    for marker in ("if .Values.secret.create", "kind: Secret", "type: Opaque", "stringData:",
                   "range $key, $value := .Values.secret.stringData"):
        assert marker in secret, marker

    sa = _template("serviceaccount.yaml")
    assert "if .Values.serviceAccount.create" in sa
    assert "automountServiceAccountToken: {{ .Values.serviceAccount.automountServiceAccountToken }}" in sa

    pvc = _template("pvc.yaml")
    for marker in ("if and .Values.persistence.enabled", "kind: PersistentVolumeClaim",
                   "toYaml .Values.persistence.accessModes", "storageClassName",
                   "storage: {{ .Values.persistence.size }}"):
        assert marker in pvc, marker

    np = _template("networkpolicy.yaml")
    for marker in ("if .Values.networkPolicy.enabled", "kind: NetworkPolicy", "- Ingress", "- Egress",
                   "ingressNamespaces", "monitoringNamespaces", "port: 53", "port: 5432",
                   "port: 6379", "port: 443", "ipBlock", "0.0.0.0/0", "10.0.0.0/8",
                   "extraEgress", "include \"ai-industry-saas.selectorLabels\""):
        assert marker in np, marker

    pdb = _template("pdb.yaml")
    for marker in ("policy/v1", "kind: PodDisruptionBudget", "minAvailable", "selectorLabels"):
        assert marker in pdb, marker

    hpa = _template("hpa.yaml")
    for marker in ("autoscaling/v2", "kind: HorizontalPodAutoscaler", "scaleTargetRef",
                   "minReplicas", "maxReplicas", "name: cpu", "name: memory", "behavior"):
        assert marker in hpa, marker

    pg = _template("postgres.yaml")
    for marker in ("if .Values.database.builtin.enabled", "kind: StatefulSet", "key: POSTGRES_PASSWORD",
                   "volumeClaimTemplates", "readinessProbe", "livenessProbe", "runAsNonRoot: true",
                   "readOnlyRootFilesystem: true", "allowPrivilegeEscalation: false",
                   "drop:", "RuntimeDefault", "volumeClaimTemplates"):
        assert marker in pg, marker
    redis = _template("redis.yaml")
    for marker in ("if .Values.redis.builtin.enabled", "kind: StatefulSet", "key: REDIS_PASSWORD",
                   "appendonly yes", "requirepass", "REDISCLI_AUTH", "runAsNonRoot: true",
                   "readOnlyRootFilesystem: true", "allowPrivilegeEscalation: false"):
        assert marker in redis, marker
    assert "--requirepass" not in redis and "redis-cli -a" not in redis
    dep_np = _template("networkpolicy-dependencies.yaml")
    assert "database.builtin.enabled" in dep_np and "redis.builtin.enabled" in dep_np
    assert "port: 5432" in dep_np and "port: 6379" in dep_np

    notes = _template("NOTES.txt")
    for marker in ("REPLACE_ME", "kubectl -n", "helm upgrade", "helm rollback", "/healthz",
                   "scripts/deploy_blue_green.py", "scripts/rotate_secrets.py"):
        assert marker in notes, marker


def test_chart_readme_covers_operations_and_rotation():
    readme = _read(CHART / "README.md")
    for marker in (
        "helm install", "helm upgrade", "helm rollback", "蓝绿发布", "密钥轮换",
        "scripts/deploy_blue_green.py", "scripts/rotate_secrets.py",
        "SNAPSHOT_ENCRYPTION_KEY", "旧密钥", "values.schema.json",
        "database.builtin.enabled", "redis.builtin.enabled",
    ):
        assert marker in readme, marker
