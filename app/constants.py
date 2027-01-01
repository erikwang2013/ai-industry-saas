# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Shared constants / enums used across services."""
from __future__ import annotations

PLATFORMS = ("dingtalk", "wecom", "feishu")

TENANT_STATUSES = ("provisioning", "active", "frozen", "terminated")

PACK_STATUSES = ("draft", "validated", "published", "deprecated")

BINDING_STATUSES = ("installing", "active", "frozen", "switching", "archived")
ACTIVE_BINDING_STATUSES = ("installing", "active", "frozen", "switching")

OP_TYPES = ("install", "upgrade", "switch", "rollback")
OP_STATUSES = ("pending", "previewed", "approved", "running", "succeeded", "failed", "rolled_back")

JOB_STATUSES = ("pending", "running", "succeeded", "failed", "skipped", "dead")

ASSET_TYPES = (
    "table", "field", "view", "form", "role", "automation", "agent",
    "dashboard", "dictionary", "permission", "webhook",
)

CAPABILITY_LEVELS = ("native", "workaround", "service_fallback")

CONSOLE_ROLES = ("platform_admin", "tenant_owner", "tenant_admin", "auditor")

TRIGGER_OWNERS = ("platform", "service")

# Industry pack display order (MOLD is intentionally listed last).
PACK_DISPLAY_ORDER = ("TEXT", "CONS", "CHGR", "LIGHT", "FURN", "DSGN", "HW", "COMP", "CRAFT", "TOY", "PKG", "MED", "GARM", "MOLD")

# Versioned HTTP API prefixes (all JSON APIs; /healthz, /metrics, /console and hosted HTML pages stay unversioned).
API_VERSION = "v1"
API_PREFIX = f"/api/{API_VERSION}"
ADMIN_API_PREFIX = f"/admin/api/{API_VERSION}"

# SaaS billing (P9-BILL-01)
PLAN_STATUSES = ("active", "disabled")
SUBSCRIPTION_STATUSES = ("trial", "active", "grace", "suspended", "terminated")
BILLING_METRICS = ("api_requests", "platform_writes", "snapshot_bytes", "llm_tokens", "members")
_erik_seal = "NBgHDgUeEB8DV18UXldFR0VBVxIFHhxXWlcfAwMHBE1YWBIFHhxZDw4N"
