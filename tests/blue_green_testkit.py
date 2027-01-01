"""Shared fake kubectl and local HTTP server helpers for blue-green deploy tests."""
from __future__ import annotations

import contextlib
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BG_SCRIPT = ROOT / "scripts" / "deploy_blue_green.py"


FAKE_KUBECTL = """#!{python}
import json, os, sys

argv = sys.argv[1:]
stdin = ""
if "-f" in argv and "-" in argv:
    stdin = sys.stdin.read()
log_path = os.environ.get("FAKE_KUBECTL_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({{"argv": argv, "stdin": stdin}}) + "\\n")

if "get" in argv and "service" in argv and "json" in argv:
    key = os.environ.get("FAKE_COLOR_KEY", "aiis.io/color")
    color = os.environ.get("FAKE_CURRENT_COLOR", "blue")
    print(json.dumps({{"spec": {{"selector": {{key: color, "app.kubernetes.io/name": "ai-industry-saas"}}}}}}))
    sys.exit(0)

if "get" in argv and "deployment" in argv and "json" in argv:
    idx = argv.index("deployment")
    name = argv[idx + 1]
    target = os.environ.get("FAKE_TARGET_DEPLOYMENT", "ai-industry-saas-green")
    applied_marker = (log_path + ".applied") if log_path else None
    if name == target and os.environ.get("FAKE_TARGET_DEPLOY_EXISTS", "1") != "1":
        if not (applied_marker and os.path.exists(applied_marker)):
            print('Error from server (NotFound): deployments.apps "%s" not found' % name, file=sys.stderr)
            sys.exit(1)
    color = os.environ.get("FAKE_CURRENT_COLOR", "blue")
    doc = {{
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {{
            "name": name,
            "resourceVersion": "42",
            "uid": "uid-1",
            "labels": {{"app.kubernetes.io/name": "ai-industry-saas", "aiis.io/color": color}},
            "annotations": {{"kubectl.kubernetes.io/last-applied-configuration": "x"}},
        }},
        "spec": {{
            "replicas": 2,
            "selector": {{"matchLabels": {{
                "app.kubernetes.io/name": "ai-industry-saas", "aiis.io/color": color,
            }}}},
            "template": {{
                "metadata": {{"labels": {{
                    "app.kubernetes.io/name": "ai-industry-saas", "aiis.io/color": color,
                }}}},
                "spec": {{"containers": [
                    {{"name": "api", "image": "ghcr.io/erikwang2013/ai-industry-saas:2.9.0"}},
                    {{"name": "sidecar", "image": "busybox:1.36"}},
                ]}},
            }},
        }},
        "status": {{"replicas": 2, "readyReplicas": int(os.environ.get("FAKE_TARGET_READY_REPLICAS", "2"))}},
    }}
    print(json.dumps(doc))
    sys.exit(0)

if "patch" in argv and "service" in argv:
    trigger = os.environ.get("FAKE_PATCH_TRIGGER")
    if trigger:
        open(trigger, "w", encoding="utf-8").write("patched")
    print("service patched")
    sys.exit(0)

if "apply" in argv:
    if log_path:
        open(log_path + ".applied", "w", encoding="utf-8").write("1")
    print("deployment applied")
    sys.exit(0)
if "set" in argv and "image" in argv:
    print("image updated")
    sys.exit(0)
if "scale" in argv:
    print("scaled")
    sys.exit(0)
if "rollout" in argv and "status" in argv:
    print("rollout complete")
    sys.exit(0)
print("ok")
"""

GOOD_METRICS = """# HELP aiis_up service up
aiis_up 1
aiis_build_info{version="2.9.0",core_version="1.0.0"} 1
aiis_http_requests_total{method="GET",path="/healthz",status="200"} 100
aiis_http_errors_total{type="none",status="200"} 0
"""

ERROR_METRICS = """aiis_up 1
aiis_build_info{version="2.9.0",core_version="1.0.0"} 1
aiis_http_requests_total{method="GET",path="/api",status="200"} 50
aiis_http_requests_total{method="GET",path="/api",status="500"} 50
aiis_http_errors_total{type="validation",status="500"} 50
"""

DOWN_METRICS = """aiis_up 0
aiis_build_info{version="2.9.0",core_version="1.0.0"} 1
"""


class _HealthHandler(http.server.BaseHTTPRequestHandler):
    def _respond(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - http.server API
        state = self.server.state
        state["hits"].append(self.path)
        if self.path == "/healthz":
            provider = state.get("health_provider")
            if provider is not None:
                status, body = provider()
            else:
                status = state.get("health_status", 200)
                body = state.get("health_body", {"status": "ok"})
            raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            self._respond(status, raw, "application/json")
            return
        if self.path == "/metrics":
            provider = state.get("metrics_provider")
            text = provider() if provider is not None else state.get("metrics", GOOD_METRICS)
            self._respond(state.get("metrics_status", 200), text.encode("utf-8"), "text/plain")
            return
        self._respond(state.get("smoke_status", 200), b"ok", "text/plain")

    def log_message(self, format, *args):  # noqa: A002 - silence test server logs
        return


@contextlib.contextmanager
def _health_server(**state):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    merged = {"hits": [], **state}
    server.state = merged
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", merged
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _fake_kubectl(tmp_path: Path) -> tuple[Path, Path]:
    path = tmp_path / "fake-kubectl"
    path.write_text(FAKE_KUBECTL.format(python=sys.executable), encoding="utf-8")
    path.chmod(0o755)
    log = tmp_path / "kubectl.log"
    return path, log


def _kubectl_calls(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _bg_run(*args: str, env: dict[str, str] | None = None, timeout: float = 30):
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, str(BG_SCRIPT), *args],
        capture_output=True, text=True, cwd=ROOT, env=merged, timeout=timeout,
    )


def _patch_calls(calls: list[dict]) -> list[str]:
    return [
        call["argv"][call["argv"].index("-p") + 1]
        for call in calls
        if "patch" in call["argv"] and "service" in call["argv"] and "-p" in call["argv"]
    ]
