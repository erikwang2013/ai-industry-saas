# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Hosted form fallback service (P2-FE-02 + P2-BE-17, design 03 §6.3-6.5).

Serves schema/submit/action, attachment metadata + local download, meta/lookup
endpoints and read-only dashboard fallback on top of RecordService/WriteGate
and the installed pack definitions/tables.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import logging
import mimetypes
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.adapters.base import AdapterContext, PlatformAdapter, PlatformError, QuerySpec, Record, TableRef
from app.adapters.registry import get_adapter
from app.audit import audit_cross_tenant_denial
from app.cache import JsonCache
from app.client_urls import join_url, normalize_base_url
from app.constants import ACTIVE_BINDING_STATUSES, API_PREFIX
from app.errors import AppError, ErrorCode
from app.v1.flow.records import IdempotencyGuard, RecordService
from app.v1.flow.locks import assert_record_unlocked
from app.v1.flow.state_machine import StateMachine
from app.v1.flow.write_gate import (
    MAX_ATTACHMENT_BYTES,
    get_actor_roles,
    get_binding_status,
    get_tenant_status,
    validate_binding,
)
from app.models import (
    PackInstalledAsset,
    PackInstalledDefinition,
    PackRegistry,
    Tenant,
    TenantPackBinding,
)
from app.v1.pack.registry import PackRegistryService
from app.v1.tenants import to_tenant_local
from app import i18n as _i18n

logger = logging.getLogger(__name__)

ATTACHMENT_MAX_COUNT = 10
ALLOWED_ATTACHMENT_EXTENSIONS = frozenset({
    "jpg", "jpeg", "png", "gif", "webp", "bmp", "pdf", "txt", "csv",
    "doc", "docx", "xls", "xlsx", "ppt", "pptx", "zip", "rar", "7z",
    "dwg", "dxf", "step", "stp", "igs", "iges", "stl", "x_t", "sldprt", "sldasm", "prt",
})
DEFAULT_UPLOAD_ROOT = Path("data/uploads")


# ---------------------------------------------------------------------------
# Form token (stdlib HMAC-SHA256, compact URL-safe payload)
# ---------------------------------------------------------------------------

def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue_form_token(secret: str, payload: Mapping[str, Any], ttl_seconds: int = 3600) -> str:
    """Sign a form token: base64url(json) + '.' + base64url(HMAC-SHA256)."""
    if not secret:
        raise ValueError("secret is required")
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping")
    for required in ("tenant_id", "tenant_code", "user_id", "roles"):
        if required not in payload:
            raise ValueError(f"token payload missing required field: {required}")
    now = int(time.time())
    body = {key: value for key, value in payload.items() if key not in ("exp", "iat", "jti")}
    body["roles"] = sorted(get_actor_roles(payload))
    body["jti"] = str(payload.get("jti") or uuid.uuid4().hex)
    body["iat"] = now
    body["exp"] = now + int(ttl_seconds)
    encoded = _b64encode(json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = _b64encode(hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).digest())
    return f"{encoded}.{signature}"


def decode_form_token(secret: str, token: str | None, *, check_expiry: bool = True) -> dict[str, Any]:
    """Verify signature and claims; expiry is optional for admin revocation lookups."""
    if not token or not isinstance(token, str):
        raise AppError(ErrorCode.UNAUTHORIZED, "缺少表单令牌", 401)
    if not secret:
        raise AppError(ErrorCode.UNAUTHORIZED, "表单令牌密钥未配置", 401)
    parts = token.strip().split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise AppError(ErrorCode.UNAUTHORIZED, "表单令牌格式无效", 401)
    encoded, signature = parts
    try:
        encoded_ascii = encoded.encode("ascii")
        signature_ascii = signature.encode("ascii")
    except UnicodeEncodeError as exc:
        raise AppError(ErrorCode.UNAUTHORIZED, "表单令牌格式无效", 401) from exc
    expected = _b64encode(hmac.new(secret.encode("utf-8"), encoded_ascii, hashlib.sha256).digest())
    if not hmac.compare_digest(signature_ascii, expected.encode("ascii")):
        raise AppError(ErrorCode.UNAUTHORIZED, "表单令牌签名无效", 401)
    try:
        payload = json.loads(_b64decode(encoded).decode("utf-8"))
    except Exception as exc:
        raise AppError(ErrorCode.UNAUTHORIZED, "表单令牌内容无效", 401) from exc
    if not isinstance(payload, dict):
        raise AppError(ErrorCode.UNAUTHORIZED, "表单令牌内容无效", 401)
    exp = payload.get("exp")
    if check_expiry and (not isinstance(exp, (int, float)) or int(exp) <= int(time.time())):
        raise AppError(ErrorCode.UNAUTHORIZED, "表单令牌已过期", 401)
    for required in ("tenant_id", "tenant_code", "user_id"):
        if payload.get(required) in (None, ""):
            raise AppError(ErrorCode.UNAUTHORIZED, "表单令牌缺少必要声明", 401)
    payload["user_id"] = str(payload["user_id"])
    if payload.get("jti") is not None:
        payload["jti"] = str(payload["jti"])
    payload["roles"] = sorted(get_actor_roles(payload))
    return payload


def verify_form_token(secret: str, token: str | None, *, db: Session | None = None,
                      request_id: str | None = None) -> dict[str, Any]:
    """Verify signature/expiry (and DB revocation when db is supplied); raises AppError 401."""
    payload = decode_form_token(secret, token, check_expiry=False)
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or int(exp) <= int(time.time()):
        if db is not None:
            from app.v1.hosted_security import audit_token_rejected
            audit_token_rejected(db, payload, reason="expired", request_id=request_id)
        raise AppError(ErrorCode.UNAUTHORIZED, "表单令牌已过期", 401)
    if db is not None:
        from app.v1.hosted_security import enforce_form_token_revocation
        enforce_form_token_revocation(db, payload, token.strip(), request_id=request_id)
    return payload


def dev_user_context(tenant_id: int, tenant_code: str, user_id: str, roles: list[str] | None = None,
                     form_code: str | None = None, name: str | None = None) -> dict[str, Any]:
    """Build a user context for direct service calls/tests (equivalent to token claims)."""
    return {
        "tenant_id": tenant_id,
        "tenant_code": tenant_code,
        "user_id": str(user_id),
        "roles": sorted(get_actor_roles(roles or [])),
        "form_code": form_code,
        "name": name or str(user_id),
    }


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------

def normalize_user_context(user_ctx: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(user_ctx, Mapping):
        raise AppError(ErrorCode.UNAUTHORIZED, "缺少用户上下文", 401)
    uid = user_ctx.get("user_id") or user_ctx.get("id") or user_ctx.get("actor_id")
    if uid in (None, ""):
        raise AppError(ErrorCode.UNAUTHORIZED, "用户上下文缺少 user_id", 401)
    out = dict(user_ctx)
    out["user_id"] = str(uid)
    out["roles"] = sorted(get_actor_roles(user_ctx))
    return out


def record_to_dict(record: Any) -> dict[str, Any]:
    if isinstance(record, Record):
        out = dict(record.fields or {})
        out["record_id"] = record.id
        out["id"] = record.id
        if record.version is not None:
            out.setdefault("version", record.version)
        if record.created_at is not None:
            out.setdefault("created_at", record.created_at)
        if record.updated_at is not None:
            out.setdefault("updated_at", record.updated_at)
        return out
    if isinstance(record, Mapping):
        if isinstance(record.get("fields"), Mapping) and record.get("id") is not None:
            out = dict(record["fields"])
            out.setdefault("record_id", record["id"])
            out.setdefault("id", record["id"])
            return out
        out = dict(record)
        if "record_id" not in out and "id" in out:
            out["record_id"] = out["id"]
        return out
    out = dict(getattr(record, "fields", None) or {})
    rid = getattr(record, "id", None)
    if rid is not None:
        out.setdefault("record_id", rid)
        out.setdefault("id", rid)
    return out


def _list_items(doc: Any, key: str) -> list[dict[str, Any]]:
    if isinstance(doc, Mapping):
        value = doc.get(key)
        return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []
    if isinstance(doc, list):
        return [item for item in doc if isinstance(item, Mapping)]
    return []


def _form_roles(form: Mapping[str, Any]) -> list[str] | None:
    raw = form.get("roles")
    if raw is None:
        raw = form.get("allowed_roles")
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    roles = [str(role) for role in raw if role is not None and str(role)]
    return roles or None


def _platform_to_app_error(exc: PlatformError) -> AppError:
    code = str(exc.code or "")
    if code == "NOT_FOUND" or exc.raw_status == 404:
        return AppError(ErrorCode.NOT_FOUND, exc.message or "记录不存在", 404)
    if code == "CONFLICT" or exc.raw_status == 409:
        return AppError(ErrorCode.CONFLICT, exc.message or "数据冲突", 409)
    if code == "VALIDATION_ERROR" or exc.raw_status in (400, 422):
        return AppError(ErrorCode.VALIDATION_ERROR, exc.message or "数据校验失败", 422)
    if code == "PERMISSION_DENIED" or exc.raw_status in (401, 403):
        return AppError(ErrorCode.FORBIDDEN, exc.message or "无权访问", 403)
    return AppError(ErrorCode.PLATFORM_OPERATION_FAILED, exc.message or code or "平台操作失败", 502,
                    {"platform_code": code})


def _safe_filename(filename: str | None) -> str:
    raw = str(filename or "").replace("\\", "/")
    name = raw.split("/")[-1].strip()
    name = "".join(ch for ch in name if ch >= " " and ch not in '<>:"|?*')
    if not name or name in (".", "..") or name.startswith("."):
        raise AppError(ErrorCode.VALIDATION_ERROR, "附件文件名无效", 422,
                       {"errors": {"filename": "invalid filename"}})
    if len(name) > 180:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 16:
            name = stem[:180 - len(ext) - 1] + "." + ext
        else:
            name = name[:180]
    return name


def _to_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _comparable(value: Any) -> Any:
    if value is None:
        return None
    number = _to_number(value)
    return number if number is not None else str(value)


def _eq_values(left: Any, right: Any) -> bool:
    if left == right:
        return True
    if left is None or right is None:
        return False
    return str(left) == str(right)


def _match_filter(record: Mapping[str, Any], flt: Mapping[str, Any], *,
                  today: date | None = None) -> bool:
    field = flt.get("field") or flt.get("key")
    op = str(flt.get("op") or flt.get("operator") or "eq").strip().lower()
    expected = flt.get("value")
    value = record.get(field) if field else None
    today_str = (today or date.today()).isoformat()
    if op in ("eq", "==", "="):
        return _eq_values(value, expected)
    if op in ("neq", "ne", "!=", "<>"):
        return not _eq_values(value, expected)
    if op == "in":
        return isinstance(expected, (list, tuple, set, frozenset)) and any(_eq_values(value, item) for item in expected)
    if op in ("not_in", "nin"):
        return not (isinstance(expected, (list, tuple, set, frozenset))
                    and any(_eq_values(value, item) for item in expected))
    if op in ("is_null", "isnull"):
        return value is None if expected is not False else value is not None
    if op in ("not_null", "is_not_null"):
        return value is not None
    if op in ("lt_today", "before_today"):
        return value is not None and str(value)[:10] < today_str
    if op == "gt_today":
        return value is not None and str(value)[:10] > today_str
    if op == "contains":
        return expected is not None and str(expected) in str(value or "")
    if op in ("gt", ">", "after", "lt", "<", "before", "gte", ">=", "lte", "<="):
        left, right = _comparable(value), _comparable(expected)
        if left is None or right is None:
            return False
        try:
            if op in ("gt", ">", "after"):
                return left > right
            if op in ("lt", "<", "before"):
                return left < right
            if op in ("gte", ">="):
                return left >= right
            return left <= right
        except TypeError:
            return False
    raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的过滤操作符: {0}', op), 422,
                   {"errors": {"op": str(op)}})


def _normalize_group_by(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw] if raw else []
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw if item]
    return []


@dataclass
class _Ctx:
    tenant: Tenant
    binding: TenantPackBinding
    pack: PackRegistry
    definitions: dict[str, Any]
    adapter: PlatformAdapter
    adapter_ctx: AdapterContext
    table_refs: dict[str, TableRef]
    user: dict[str, Any]
    roles: set[str]


class HostedFormService:
    """Hosted form fallback entry points bound to a control-plane DB session."""

    # Dashboard cache with single-flight, TTL jitter and bounded entries.
    # Backed by Redis when settings.redis_url is configured (see app.cache);
    # otherwise process-local (shortcut: in-memory only, configure redis_url
    # when deployed multi-instance).
    _dashboard_store = JsonCache("aiis:dashboard", max_entries=256)
    _dashboard_cache_max_entries = 256

    def __init__(self, db: Session, *, adapter_factory=None, secret: str | None = None,
                 upload_root: str | Path | None = None,
                 idempotency: IdempotencyGuard | None = None,
                 public_base_url: str = ""):
        self.db = db
        self.adapter_factory = adapter_factory
        self.secret = secret
        self.upload_root = Path(upload_root) if upload_root else DEFAULT_UPLOAD_ROOT
        self.idempotency = idempotency
        self.public_base_url = normalize_base_url(public_base_url)
        self.dashboard_cache_ttl = 60.0

    # -- context ---------------------------------------------------------
    def _adapter(self, platform: str) -> PlatformAdapter:
        factory = self.adapter_factory
        if factory is None:
            return get_adapter(platform)
        if isinstance(factory, PlatformAdapter):
            return factory
        if isinstance(factory, type):
            return factory(platform=platform)
        try:
            return factory(platform)
        except TypeError:
            return factory()

    def _table_refs(self, tenant: Tenant, binding: TenantPackBinding) -> dict[str, TableRef]:
        rows = (self.db.query(PackInstalledAsset)
                .filter(PackInstalledAsset.tenant_id == tenant.id,
                        PackInstalledAsset.asset_type == "table",
                        PackInstalledAsset.status == "active",
                        PackInstalledAsset.pack_id == binding.pack_id,
                        PackInstalledAsset.pack_version == binding.pack_version)
                .all())
        refs: dict[str, TableRef] = {}
        for row in rows:
            ref = row.platform_ref if isinstance(row.platform_ref, dict) else {}
            table_id = ref.get("table_id")
            if not table_id:
                continue
            key = str(ref.get("key") or ref.get("table_key") or row.asset_key)
            tref = TableRef(table_id=str(table_id), name=str(ref.get("name") or row.asset_key), key=key)
            for alias in (row.asset_key, key, ref.get("table_key"), ref.get("name")):
                if isinstance(alias, str) and alias:
                    refs.setdefault(alias, tref)
        return refs

    async def _resolve(self, tenant_code: str | None, user_ctx: Mapping[str, Any] | None, *,
                       request_id: str | None = None,
                       idempotency_key: str | None = None) -> _Ctx:
        user = normalize_user_context(user_ctx)
        code = tenant_code or user.get("tenant_code")
        if not code:
            raise AppError(ErrorCode.VALIDATION_ERROR, "缺少租户编码 tenant_code", 422)
        if user.get("tenant_code") is not None and str(user["tenant_code"]) != str(code):
            try:
                token_tid = int(user.get("tenant_id"))
            except (TypeError, ValueError):
                token_tid = None
            audit_cross_tenant_denial(
                self.db, actor_id=str(user.get("user_id") or "unknown"), actor_type="hosted_user",
                tenant_id=token_tid, target_tenant_code=str(code), action="tenant.access_denied",
                object_type="tenant", object_id=str(code), reason="tenant_mismatch",
                request_id=request_id,
                after={"token_tenant_code": str(user["tenant_code"]),
                       "requested_tenant_code": str(code), "user_id": user.get("user_id")},
            )
            raise AppError(ErrorCode.FORBIDDEN, "表单令牌与租户不匹配", 403)
        if user.get("tenant_id") is None and user.get("tenant_code") is None:
            raise AppError(ErrorCode.FORBIDDEN, "用户上下文缺少租户", 403)
        tenant = self.db.query(Tenant).filter(Tenant.tenant_code == str(code)).first()
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('租户不存在: {0}', code), 404)
        if user.get("tenant_id") is not None:
            try:
                token_tid = int(user["tenant_id"])
            except (TypeError, ValueError):
                token_tid = None
            if token_tid != tenant.id:
                audit_cross_tenant_denial(
                    self.db, actor_id=str(user.get("user_id") or "unknown"), actor_type="hosted_user",
                    tenant_id=tenant.id, target_tenant_id=tenant.id, target_tenant_code=tenant.tenant_code,
                    action="tenant.access_denied", object_type="tenant", object_id=str(tenant.id),
                    reason="token_tenant_mismatch", request_id=request_id,
                    after={"token_tenant_id": token_tid, "token_tenant_code": user.get("tenant_code"),
                           "user_id": user.get("user_id")},
                )
                raise AppError(ErrorCode.FORBIDDEN, "表单令牌与租户不匹配", 403)
        binding = (self.db.query(TenantPackBinding)
                   .filter(TenantPackBinding.tenant_id == tenant.id,
                           TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES))
                   .order_by(TenantPackBinding.id.desc()).first())
        if binding is None:
            raise AppError(ErrorCode.CONFLICT, "租户尚未绑定行业包", 409,
                           {"tenant_code": tenant.tenant_code})
        validate_binding(get_tenant_status(tenant), get_binding_status(binding))
        pack = (self.db.query(PackRegistry)
                .filter(PackRegistry.pack_id == binding.pack_id,
                        PackRegistry.version == binding.pack_version).first())
        if pack is None:
            raise AppError(ErrorCode.PACK_NOT_FOUND,
                           _i18n.L('行业包不存在: {0}@{1}', binding.pack_id, binding.pack_version), 404)
        adapter = self._adapter(tenant.platform)
        actx = AdapterContext(tenant_id=tenant.id, platform=tenant.platform,
                              request_id=request_id, idempotency_key=idempotency_key)
        return _Ctx(
            tenant=tenant, binding=binding, pack=pack,
            definitions=PackRegistryService.get_definitions(pack),
            adapter=adapter, adapter_ctx=actx,
            table_refs=self._table_refs(tenant, binding),
            user=user, roles=set(user["roles"]),
        )

    async def resolve_context(self, tenant_code: str | None, user_ctx: Mapping[str, Any] | None, *,
                              request_id: str | None = None,
                              idempotency_key: str | None = None) -> _Ctx:
        """Public read-only wrapper for sibling hosted APIs to reuse tenant/pack resolution."""
        return await self._resolve(tenant_code, user_ctx, request_id=request_id,
                                   idempotency_key=idempotency_key)

    async def _call(self, awaitable):
        try:
            return await awaitable
        except PlatformError as exc:
            raise _platform_to_app_error(exc) from exc

    async def _entity_table(self, ctx: _Ctx, entity: str) -> TableRef:
        ref = ctx.table_refs.get(entity)
        if ref is not None:
            return ref
        pack_id = str(ctx.binding.pack_id)
        prefixed = (f"{pack_id.lower()}_{entity}", f"{pack_id}_{entity}")
        for alias in prefixed:
            ref = ctx.table_refs.get(alias)
            if ref is not None:
                return ref
        inspect = getattr(ctx.adapter, "inspect_assets", None)
        if callable(inspect):
            try:
                assets = await inspect(ctx.adapter_ctx)
            except Exception:
                assets = {}
            tables = assets.get("tables") if isinstance(assets, Mapping) else None
            if isinstance(tables, Mapping):
                for table_id, info in tables.items():
                    if not isinstance(info, Mapping):
                        continue
                    if info.get("key") == entity or info.get("name") in (entity, *prefixed):
                        return TableRef(table_id=str(table_id),
                                        name=str(info.get("name") or entity),
                                        key=str(info.get("key") or entity))
        raise AppError(ErrorCode.NOT_FOUND, _i18n.L('实体数据表不存在: {0}', entity), 404, {"entity": entity})

    # -- definitions -----------------------------------------------------
    def _installed_definition(self, ctx: _Ctx, def_type: str, code: str) -> dict[str, Any] | None:
        row = (self.db.query(PackInstalledDefinition)
               .filter(PackInstalledDefinition.tenant_id == ctx.tenant.id,
                       PackInstalledDefinition.def_type == def_type,
                       PackInstalledDefinition.code == code).first())
        return row.body_json if row is not None and isinstance(row.body_json, dict) else None

    def _entity_def(self, ctx: _Ctx, entity: str) -> dict[str, Any]:
        for ent in _list_items(ctx.definitions.get("entities"), "entities"):
            if ent.get("key") == entity:
                return dict(ent)
        return {}

    def _form_def(self, ctx: _Ctx, form_code: str) -> dict[str, Any]:
        body = self._installed_definition(ctx, "form", form_code)
        if body is not None:
            return body
        for form in _list_items(ctx.definitions.get("forms"), "forms"):
            if form.get("key") == form_code:
                return dict(form)
        raise AppError(ErrorCode.NOT_FOUND, _i18n.L('表单不存在: {0}', form_code), 404, {"form_code": form_code})

    def _role_defs(self, ctx: _Ctx) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for role in _list_items(ctx.definitions.get("roles"), "roles"):
            if role.get("key"):
                out[str(role["key"])] = dict(role)
        rows = (self.db.query(PackInstalledDefinition)
                .filter(PackInstalledDefinition.tenant_id == ctx.tenant.id,
                        PackInstalledDefinition.def_type == "role").all())
        for row in rows:
            if isinstance(row.body_json, dict) and row.code:
                out[row.code] = {**out.get(row.code, {}), **row.body_json}
        return out

    def _dictionary_defs(self, ctx: _Ctx) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for dictionary in _list_items(ctx.definitions.get("dictionaries"), "dictionaries"):
            if dictionary.get("code"):
                out[str(dictionary["code"])] = dict(dictionary)
        return out

    def _state_machine_for(self, ctx: _Ctx, entity: str) -> StateMachine | None:
        candidates: list[Mapping[str, Any]] = []
        rows = (self.db.query(PackInstalledDefinition)
                .filter(PackInstalledDefinition.tenant_id == ctx.tenant.id,
                        PackInstalledDefinition.def_type == "state").all())
        for row in rows:
            if isinstance(row.body_json, dict):
                candidates.append(row.body_json)
        raw = ctx.definitions.get("states")
        if isinstance(raw, Mapping):
            candidates.append(raw)
        for body in candidates:
            if "states" not in body and isinstance(body.get("state_machine"), Mapping):
                body = body["state_machine"]
            if body.get("entity") != entity:
                continue
            try:
                return StateMachine(body)
            except AppError as exc:
                logger.warning("invalid state definition for %s: %s", entity, exc.message)
                return None
        return None

    def _check_form_claim(self, user: Mapping[str, Any], form_code: str) -> None:
        claimed = user.get("form_code")
        if claimed and str(claimed) != form_code:
            raise AppError(ErrorCode.FORBIDDEN, "表单令牌与表单不匹配", 403,
                           {"token_form_code": claimed, "form_code": form_code})

    @staticmethod
    def _require_roles(ctx: _Ctx, allowed: list[str] | None, message: str = "当前角色无权访问该表单") -> None:
        if not allowed or "*" in allowed:
            return
        if not ctx.roles.intersection(allowed):
            raise AppError(ErrorCode.FORBIDDEN, message, 403,
                           {"roles": sorted(ctx.roles), "allowed_roles": sorted(allowed)})

    def _actor(self, ctx: _Ctx) -> dict[str, Any]:
        actor = {"id": ctx.user["user_id"], "actor_type": "user", "roles": sorted(ctx.roles)}
        if ctx.user.get("name"):
            actor["name"] = ctx.user["name"]
        return actor

    def _build_form_spec(self, form: Mapping[str, Any], entity_def: Mapping[str, Any],
                         form_code: str | None = None) -> dict[str, Any]:
        entity_fields = {f["key"]: dict(f) for f in (entity_def.get("fields") or [])
                         if isinstance(f, Mapping) and f.get("key")}
        raw = form.get("fields")
        entries = raw if isinstance(raw, list) else list(entity_fields.keys())
        fields: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in entries:
            if isinstance(entry, Mapping):
                key = entry.get("key") or entry.get("field") or entry.get("name")
                if not isinstance(key, str) or not key:
                    continue
                spec = dict(entity_fields.get(key, {}))
                spec.update(entry)
                spec["key"] = key
            elif isinstance(entry, str) and entry:
                key = entry
                spec = dict(entity_fields.get(key, {}))
                spec["key"] = key
            else:
                continue
            if key in seen:
                continue
            meta = spec.get("meta") if isinstance(spec.get("meta"), Mapping) else {}
            if meta.get("computed") is True or spec.get("type") == "computed":
                spec.setdefault("readonly", True)
            fields.append(spec)
            seen.add(key)
        raw_required = form.get("required") or []
        required_keys = {str(k) for k in (raw_required if isinstance(raw_required, (list, tuple, set)) else [raw_required]) if k}
        for key in sorted(required_keys):
            if key not in seen:
                spec = dict(entity_fields.get(key, {}))
                spec["key"] = key
                fields.append(spec)
                seen.add(key)
        for spec in fields:
            if spec["key"] in required_keys:
                spec["required"] = True
        spec_doc: dict[str, Any] = {
            "key": form_code or form.get("key") or "",
            "entity": form.get("entity"),
            "fields": fields,
            "roles": _form_roles(form) or [],
            "required": [],
            "allow_extra": bool(form.get("allow_extra") or form.get("allowExtra")),
        }
        for key in ("rules", "guards", "validators", "readonly", "read_only", "computed"):
            if form.get(key) is not None:
                spec_doc[key] = form[key]
        return spec_doc

    def _record_service(self, ctx: _Ctx, *, entity_key: str, form: Mapping[str, Any],
                        form_spec: dict[str, Any], action: str | None,
                        sm: StateMachine | None) -> RecordService:
        forms: dict[str, Any] = {str(form_spec.get("key")): form_spec}
        if action:
            forms[f"{entity_key}.{action}"] = form_spec
            forms[f"{entity_key}:{action}"] = form_spec
            forms[action] = form_spec
        return RecordService(
            ctx.adapter, ctx.adapter_ctx, ctx.tenant, ctx.binding,
            state_machine=sm, forms=forms, tables=ctx.table_refs,
            audit_table_ref=ctx.table_refs.get("base_operation_log"),
            idempotency=self.idempotency, db=self.db,
        )

    @staticmethod
    def _scoped_idempotency(ctx: _Ctx, scope: str, key: str | None) -> str | None:
        if not key:
            return None
        user_id = ctx.user.get("user_id") or "anonymous"
        return f"{ctx.tenant.id}:{user_id}:{scope}:{key}"

    async def _form_context(self, tenant_code: str | None, form_code: str,
                            user_ctx: Mapping[str, Any] | None, *, request_id: str | None = None,
                            idempotency_key: str | None = None) -> tuple[_Ctx, dict[str, Any], str]:
        ctx = await self._resolve(tenant_code, user_ctx, request_id=request_id, idempotency_key=idempotency_key)
        self._check_form_claim(ctx.user, form_code)
        form = self._form_def(ctx, form_code)
        self._require_roles(ctx, _form_roles(form))
        entity_key = form.get("entity")
        if not isinstance(entity_key, str) or not entity_key:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('表单 {0} 未配置实体', form_code), 422)
        return ctx, form, entity_key

    # -- schema ----------------------------------------------------------
    def _schema_field(self, spec: Mapping[str, Any], dict_defs: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
        meta = spec.get("meta") if isinstance(spec.get("meta"), Mapping) else {}
        key = spec["key"]
        ftype = spec.get("type") or "string"
        dict_code = meta.get("dict") or meta.get("dict_code") or spec.get("dict_code")
        labels = meta.get("labels") if isinstance(meta.get("labels"), Mapping) else {}
        raw_options = spec.get("options") or meta.get("options")
        options: list[dict[str, Any]] = []
        if isinstance(raw_options, Mapping):
            for value, label in raw_options.items():
                options.append({"value": value, "label": str(labels.get(value, label))})
        elif isinstance(raw_options, (list, tuple)):
            for option in raw_options:
                if isinstance(option, Mapping):
                    value = option.get("value", option.get("code", option.get("key")))
                    label = option.get("label", option.get("name", option.get("text", value)))
                    options.append({"value": value, "label": str(label)})
                elif option is not None:
                    options.append({"value": option, "label": str(labels.get(option, option))})
        elif dict_code and dict_code in dict_defs:
            for item in dict_defs[dict_code].get("items") or []:
                if isinstance(item, Mapping):
                    value = item.get("code") or item.get("value")
                    if value is not None:
                        options.append({"value": value, "label": str(item.get("label") or item.get("name") or value)})
        if not options and ftype == "boolean":
            options = [{"value": True, "label": "是"}, {"value": False, "label": "否"}]
        default = meta.get("default") if "default" in meta else spec.get("default")
        return {
            "key": key,
            "label": spec.get("label") or spec.get("name") or key,
            "type": ftype,
            "required": bool(spec.get("required")),
            "readonly": bool(spec.get("readonly") or spec.get("read_only")
                             or spec.get("computed") or ftype == "computed"),
            "options": options,
            "dict_code": dict_code,
            "default": default,
            "placeholder": spec.get("placeholder") or meta.get("placeholder"),
            "help": spec.get("help") or meta.get("help"),
            "ref": spec.get("ref") or meta.get("ref"),
        }

    async def get_schema(self, tenant_code: str | None, form_code: str,
                         user_ctx: Mapping[str, Any] | None, record_id: str | None = None, *,
                         request_id: str | None = None) -> dict[str, Any]:
        ctx, form, entity_key = await self._form_context(tenant_code, form_code, user_ctx, request_id=request_id)
        entity_def = self._entity_def(ctx, entity_key)
        form_spec = self._build_form_spec(form, entity_def, form_code)
        dict_defs = self._dictionary_defs(ctx)
        fields = [self._schema_field(spec, dict_defs) for spec in form_spec["fields"]]
        sm = self._state_machine_for(ctx, entity_key)
        record: dict[str, Any] | None = None
        allowed_actions: list[dict[str, Any]] = []
        if record_id:
            table = await self._entity_table(ctx, entity_key)
            raw = await self._call(ctx.adapter.get_record(ctx.adapter_ctx, table, str(record_id)))
            record = record_to_dict(raw)
            if not self._apply_data_scope(ctx, [record]):
                raise AppError(ErrorCode.FORBIDDEN, "当前角色无权访问该记录", 403,
                               {"record_id": str(record_id)})
            if sm is not None and record.get("status") is not None:
                try:
                    allowed_actions = sm.allowed_actions(record["status"], context=record,
                                                          roles=sorted(ctx.roles))
                except AppError:
                    allowed_actions = []
        return {
            "tenant_code": ctx.tenant.tenant_code,
            "tenant": {
                "id": ctx.tenant.id,
                "tenant_code": ctx.tenant.tenant_code,
                "name": ctx.tenant.name,
            },
            "form_code": form_code,
            "form": {
                "key": form_code,
                "name": form.get("name") or form_code,
                "entity": entity_key,
                "action": form.get("action"),
                "hosted": bool(form.get("hosted", True)),
                "requires_server_validation": bool(form.get("requires_server_validation")),
            },
            "entity": {"key": entity_key, "label": entity_def.get("label") or entity_def.get("name") or entity_key},
            "fields": fields,
            "record": record,
            "record_id": record_id,
            "allowed_actions": allowed_actions,
            "initial_state": sm.initial_state if sm is not None else None,
            "user": {
                "user_id": ctx.user.get("user_id"),
                "name": ctx.user.get("name") or ctx.user.get("user_id"),
                "roles": sorted(ctx.roles),
            },
        }

    # -- submit / action -------------------------------------------------
    async def _enforce_record_scope(self, ctx: _Ctx, entity_key: str, record_id: str) -> None:
        """Reject writes to records outside the caller's data_scope (same rule as get_schema)."""
        table = await self._entity_table(ctx, entity_key)
        raw = await self._call(ctx.adapter.get_record(ctx.adapter_ctx, table, str(record_id)))
        if not self._apply_data_scope(ctx, [record_to_dict(raw)]):
            raise AppError(ErrorCode.FORBIDDEN, "当前角色无权访问该记录", 403,
                           {"record_id": str(record_id)})

    async def _list_all_records(self, ctx: _Ctx, table: TableRef, *,
                                filters: Mapping[str, Any] | None = None,
                                page_size: int = 200, max_pages: int = 100) -> list[Any]:
        items: list[Any] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = await self._call(ctx.adapter.list_records(
                ctx.adapter_ctx, table,
                QuerySpec(filters=dict(filters or {}), limit=page_size, cursor=cursor),
            ))
            items.extend(page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        return items

    async def authorize_business_record(self, ctx: _Ctx, entity_key: str, record_id: Any) -> dict[str, Any]:
        """Verify role/form-claim/data-scope and record existence before approval submit."""
        forms = [f for f in _list_items(ctx.definitions.get("forms"), "forms")
                 if f.get("entity") == entity_key]
        if not forms:
            raise AppError(ErrorCode.FORBIDDEN, "当前角色无权访问该实体", 403,
                           {"entity": entity_key, "roles": sorted(ctx.roles)})
        allowed = False
        for form in forms:
            roles = _form_roles(form)
            if not roles or "*" in roles or ctx.roles.intersection(roles):
                allowed = True
                break
        if not allowed:
            raise AppError(ErrorCode.FORBIDDEN, "当前角色无权访问该实体", 403,
                           {"entity": entity_key, "roles": sorted(ctx.roles)})
        claimed = ctx.user.get("form_code")
        if claimed:
            claimed_forms = [f for f in forms if f.get("key") == claimed]
            if not claimed_forms:
                raise AppError(ErrorCode.FORBIDDEN, "表单令牌与表单不匹配", 403,
                               {"token_form_code": claimed, "form_code": entity_key})
            self._require_roles(ctx, _form_roles(claimed_forms[0]))
        table = await self._entity_table(ctx, entity_key)
        raw = await self._call(ctx.adapter.get_record(ctx.adapter_ctx, table, str(record_id)))
        record = record_to_dict(raw)
        if not self._apply_data_scope(ctx, [record]):
            raise AppError(ErrorCode.FORBIDDEN, "当前角色无权访问该记录", 403,
                           {"record_id": str(record_id)})
        return record

    async def _enforce_business_scope(self, ctx: _Ctx, business_type: Any, business_id: Any) -> None:
        """Apply data_scope to the business record an attachment belongs to, when it exists."""
        entity_key = str(business_type or "")
        if not entity_key or not self._entity_def(ctx, entity_key):
            return
        table = await self._entity_table(ctx, entity_key)
        try:
            raw = await ctx.adapter.get_record(ctx.adapter_ctx, table, str(business_id))
        except PlatformError:
            return
        if not self._apply_data_scope(ctx, [record_to_dict(raw)]):
            raise AppError(ErrorCode.FORBIDDEN, "当前角色无权访问该记录", 403,
                           {"record_id": str(business_id)})

    async def submit(self, tenant_code: str | None, form_code: str, payload: Mapping[str, Any] | None,
                     user_ctx: Mapping[str, Any] | None, request_id: str | None = None,
                     idempotency_key: str | None = None, *, record_id: str | None = None,
                     action: str | None = None) -> dict[str, Any]:
        ctx, form, entity_key = await self._form_context(
            tenant_code, form_code, user_ctx, request_id=request_id, idempotency_key=idempotency_key)
        if action:
            return await self._do_action(ctx, form, entity_key, form_code, action, record_id, payload,
                                         request_id, idempotency_key)
        if payload is None:
            payload = {}
        if not isinstance(payload, Mapping):
            raise AppError(ErrorCode.VALIDATION_ERROR, "表单数据必须为对象", 422,
                           {"errors": {"_payload": "must be an object"}})
        if record_id:
            await self._enforce_record_scope(ctx, entity_key, str(record_id))
            self._assert_unlocked(ctx, entity_key, str(record_id))
        entity_def = self._entity_def(ctx, entity_key)
        form_spec = self._build_form_spec(form, entity_def, form_code)
        sm = self._state_machine_for(ctx, entity_key)
        service = self._record_service(ctx, entity_key=entity_key, form=form,
                                       form_spec=form_spec, action=None, sm=sm)
        try:
            result = await service.submit_form(
                entity_key, dict(payload), form_key=form_code,
                record_id=str(record_id) if record_id else None,
                actor=self._actor(ctx), request_id=request_id,
                idempotency_key=self._scoped_idempotency(ctx, form_code, idempotency_key),
            )
        except PlatformError as exc:
            raise _platform_to_app_error(exc) from exc
        self.clear_dashboard_cache()
        return {"record": result["record"], "allowed_actions": result.get("allowed_actions", [])}

    async def _do_action(self, ctx: _Ctx, form: Mapping[str, Any], entity_key: str, form_code: str,
                         action: str, record_id: str | None, payload: Mapping[str, Any] | None,
                         request_id: str | None, idempotency_key: str | None) -> dict[str, Any]:
        if not record_id:
            raise AppError(ErrorCode.VALIDATION_ERROR, "缺少记录ID record_id", 422,
                           {"errors": {"record_id": "is required"}})
        if payload is None:
            payload = {}
        if not isinstance(payload, Mapping):
            raise AppError(ErrorCode.VALIDATION_ERROR, "动作数据必须为对象", 422,
                           {"errors": {"_payload": "must be an object"}})
        await self._enforce_record_scope(ctx, entity_key, str(record_id))
        self._assert_unlocked(ctx, entity_key, str(record_id))
        entity_def = self._entity_def(ctx, entity_key)
        form_spec = self._build_form_spec(form, entity_def, form_code)
        sm = self._state_machine_for(ctx, entity_key)
        if sm is None:
            raise AppError(ErrorCode.INVALID_TRANSITION, "该实体未配置状态机", 409,
                           {"current_state": None, "action": action, "allowed_actions": []})
        service = self._record_service(ctx, entity_key=entity_key, form=form,
                                       form_spec=form_spec, action=action, sm=sm)
        try:
            result = await service.action(
                entity_key, str(record_id), action, dict(payload),
                actor=self._actor(ctx), request_id=request_id,
                idempotency_key=self._scoped_idempotency(ctx, f"{form_code}:{action}", idempotency_key),
            )
        except PlatformError as exc:
            raise _platform_to_app_error(exc) from exc
        self.clear_dashboard_cache()
        return {"record": result["record"], "allowed_actions": result.get("allowed_actions", [])}

    async def perform_action(self, tenant_code: str | None, form_code: str, action: str,
                             record_id: str | None, payload: Mapping[str, Any] | None,
                             user_ctx: Mapping[str, Any] | None, request_id: str | None = None,
                             idempotency_key: str | None = None) -> dict[str, Any]:
        ctx, form, entity_key = await self._form_context(
            tenant_code, form_code, user_ctx, request_id=request_id, idempotency_key=idempotency_key)
        return await self._do_action(ctx, form, entity_key, form_code, action, record_id, payload,
                                     request_id, idempotency_key)

    # -- record deletion (soft by default, hard only for super permission) ----
    def _assert_unlocked(self, ctx: _Ctx, entity_key: str, record_id: str) -> None:
        assert_record_unlocked(self.db, ctx.tenant.id, entity_key, str(record_id))

    def _delete_service(self, ctx: _Ctx) -> RecordService:
        return RecordService(
            ctx.adapter, ctx.adapter_ctx, ctx.tenant, ctx.binding,
            tables=ctx.table_refs,
            audit_table_ref=ctx.table_refs.get("base_operation_log"),
            idempotency=self.idempotency, db=self.db,
        )

    async def _perform_delete(self, service: RecordService, ctx: _Ctx, entity_key: str,
                              record_id: str, *, mode: str | None, confirm_text: str | None,
                              status: str, reason: str | None, request_id: str | None,
                              idempotency_key: str | None) -> dict:
        mode_norm = str(mode or "soft").strip().lower()
        try:
            if mode_norm == "hard":
                result = await service.hard_delete(
                    entity_key, record_id, actor=self._actor(ctx), request_id=request_id,
                    confirm_text=confirm_text, reason=reason, idempotency_key=idempotency_key,
                )
            elif mode_norm == "soft":
                result = await service.logical_delete(
                    entity_key, record_id, actor=self._actor(ctx), request_id=request_id,
                    status=status or "cancelled", reason=reason,
                    idempotency_key=idempotency_key,
                )
            else:
                raise AppError(ErrorCode.VALIDATION_ERROR, "mode 仅支持 soft 或 hard", 422)
        except PlatformError as exc:
            raise _platform_to_app_error(exc) from exc
        self.clear_dashboard_cache()
        return result

    async def delete_record(self, tenant_code: str | None, form_code: str, record_id: str,
                            user_ctx: Mapping[str, Any] | None, *, confirm: bool = False,
                            mode: str = "soft", confirm_text: str | None = None,
                            status: str = "cancelled", reason: str | None = None,
                            request_id: str | None = None,
                            idempotency_key: str | None = None) -> dict[str, Any]:
        """Delete a record via a hosted form token: soft by default; hard needs super role."""
        if not confirm:
            raise AppError(ErrorCode.CONFIRM_REQUIRED, "删除操作需要二次确认", 409,
                           {"confirm": "required"})
        ctx, form, entity_key = await self._form_context(
            tenant_code, form_code, user_ctx, request_id=request_id,
            idempotency_key=idempotency_key,
        )
        await self._enforce_record_scope(ctx, entity_key, str(record_id))
        self._assert_unlocked(ctx, entity_key, str(record_id))
        service = self._delete_service(ctx)
        return await self._perform_delete(
            service, ctx, entity_key, str(record_id), mode=mode, confirm_text=confirm_text,
            status=status, reason=reason, request_id=request_id,
            idempotency_key=self._scoped_idempotency(ctx, f"delete:{form_code}", idempotency_key),
        )

    async def admin_delete_record(self, tenant: Any, entity_key: str, record_id: str,
                                  user_ctx: Mapping[str, Any] | None, *, confirm: bool = False,
                                  mode: str = "soft", confirm_text: str | None = None,
                                  status: str = "cancelled", reason: str | None = None,
                                  request_id: str | None = None) -> dict[str, Any]:
        """Console/admin record delete: non-super roles may only soft-delete."""
        if not confirm:
            raise AppError(ErrorCode.CONFIRM_REQUIRED, "删除操作需要二次确认", 409,
                           {"confirm": "required"})
        ctx = await self._resolve(getattr(tenant, "tenant_code", None), user_ctx,
                                  request_id=request_id)
        entity_key = str(entity_key or "").strip()
        if not entity_key or entity_key.lower().startswith("base_") \
                or not self._entity_def(ctx, entity_key):
            raise AppError(ErrorCode.FORBIDDEN, "仅允许删除行业包业务实体记录", 403,
                           {"entity_key": entity_key})
        await self._entity_table(ctx, entity_key)
        self._assert_unlocked(ctx, entity_key, str(record_id))
        service = self._delete_service(ctx)
        return await self._perform_delete(
            service, ctx, entity_key, str(record_id), mode=mode, confirm_text=confirm_text,
            status=status, reason=reason, request_id=request_id, idempotency_key=None,
        )

    # -- attachments -----------------------------------------------------
    async def _audit(self, ctx: _Ctx, *, action: str, object_type: str, object_id: Any,
                     after: Mapping[str, Any] | None = None, result: str = "success",
                     reason: str | None = None, request_id: str | None = None) -> None:
        table = ctx.table_refs.get("base_operation_log")
        if table is None:
            return
        record = {
            "actor_type": "user",
            "actor_id": str(ctx.user.get("user_id") or ""),
            "platform": ctx.tenant.platform,
            "action": action,
            "object_type": object_type,
            "object_id": str(object_id or ""),
            "before_json": None,
            "after_json": json.dumps(after, ensure_ascii=False, default=str) if after is not None else None,
            "request_id": request_id or ctx.adapter_ctx.request_id,
            "pack_id": ctx.binding.pack_id,
            "pack_version": ctx.binding.pack_version,
            "result": result,
            "reason": reason,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            await ctx.adapter.create_record(ctx.adapter_ctx, table, record)
        except Exception:
            logger.warning("hosted audit write failed: %s %s", action, object_id, exc_info=True)

    def _require_business_access(self, ctx: _Ctx, business_type: Any, uploader: str = "") -> None:
        forms = [f for f in _list_items(ctx.definitions.get("forms"), "forms")
                 if f.get("entity") == business_type]
        if not forms:
            if not uploader or uploader != str(ctx.user.get("user_id") or ""):
                raise AppError(ErrorCode.FORBIDDEN, "当前角色无权访问该附件", 403)
            return
        for form in forms:
            allowed = _form_roles(form)
            if not allowed or "*" in allowed or ctx.roles.intersection(allowed):
                return
        if uploader and uploader == str(ctx.user.get("user_id") or ""):
            return
        raise AppError(ErrorCode.FORBIDDEN, "当前角色无权访问该附件", 403,
                       {"business_type": business_type, "roles": sorted(ctx.roles)})

    async def create_attachment_meta(self, tenant_code: str | None, business_type: str, business_id: str,
                                     field_code: str, filename: str | None, content_bytes: bytes,
                                     user_ctx: Mapping[str, Any] | None, *, mime: str | None = None,
                                     form_code: str | None = None, request_id: str | None = None
                                     ) -> dict[str, Any]:
        ctx = await self._resolve(tenant_code, user_ctx, request_id=request_id)
        if form_code:
            self._check_form_claim(ctx.user, form_code)
            form = self._form_def(ctx, form_code)
            self._require_roles(ctx, _form_roles(form))
        elif not ctx.roles:
            raise AppError(ErrorCode.FORBIDDEN, "缺少角色，无法上传附件", 403)
        validate_binding(get_tenant_status(ctx.tenant), get_binding_status(ctx.binding))
        if not business_type or not business_id or not field_code:
            raise AppError(ErrorCode.VALIDATION_ERROR, "缺少附件业务字段", 422,
                           {"errors": {"business_type": "business_type/business_id/field_code required"}})
        safe = _safe_filename(filename)
        ext = safe.rsplit(".", 1)[-1].lower() if "." in safe else ""
        if ext not in ALLOWED_ATTACHMENT_EXTENSIONS:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的附件类型: {0}', ext or '无扩展名'), 422,
                           {"errors": {"filename": "unsupported file type"},
                            "allowed_extensions": sorted(ALLOWED_ATTACHMENT_EXTENSIONS)})
        data = bytes(content_bytes or b"")
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise AppError(ErrorCode.VALIDATION_ERROR, "附件大小超过 20MB 限制", 413,
                           {"errors": {"file": "max 20MB"}, "max_bytes": MAX_ATTACHMENT_BYTES})
        table = await self._entity_table(ctx, "base_attachment")
        existing = await self._call(ctx.adapter.list_records(
            ctx.adapter_ctx, table,
            QuerySpec(filters={"business_type": business_type, "business_id": str(business_id),
                               "field_code": field_code, "status": "active"},
                      limit=ATTACHMENT_MAX_COUNT + 1)))
        if len(existing.items) >= ATTACHMENT_MAX_COUNT:
            raise AppError(ErrorCode.VALIDATION_ERROR, "附件数量超过限制", 422,
                           {"errors": {"file": f"max {ATTACHMENT_MAX_COUNT} attachments"}})
        root = self.upload_root.resolve()
        tenant_dir = (root / ctx.tenant.tenant_code).resolve()
        tenant_dir.mkdir(parents=True, exist_ok=True)
        target = (tenant_dir / f"{uuid.uuid4().hex}_{safe}").resolve()
        if target.parent != tenant_dir:
            raise AppError(ErrorCode.VALIDATION_ERROR, "附件路径无效", 422)
        target.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        detected_mime = (mime or "").strip()
        if not detected_mime or detected_mime == "application/octet-stream":
            detected_mime = mimetypes.guess_type(safe)[0] or detected_mime or "application/octet-stream"
        fields = {
            "business_type": str(business_type),
            "business_id": str(business_id),
            "field_code": str(field_code),
            "filename": safe,
            "mime": detected_mime,
            "size_bytes": len(data),
            "cloud_link": str(target),
            "url_expires_at": None,
            "sha256": digest,
            "sensitivity_level": "internal",
            "watermark_flag": False,
            "uploaded_by": str(ctx.user.get("user_id") or ""),
            "status": "active",
            "record_status": "active",
        }
        try:
            rec = await ctx.adapter.create_record(ctx.adapter_ctx, table, fields)
        except PlatformError as exc:
            target.unlink(missing_ok=True)
            raise _platform_to_app_error(exc) from exc
        download_url = join_url(self.public_base_url, f"{API_PREFIX}/attachments/{rec.id}/download")
        meta = {
            "id": rec.id,
            "attachment_id": rec.id,
            "business_type": str(business_type),
            "business_id": str(business_id),
            "field_code": str(field_code),
            "filename": safe,
            "mime": detected_mime,
            "size_bytes": len(data),
            "sha256": digest,
            "cloud_link": str(target),
            "download_url": download_url,
            "url": download_url,
            "uploaded_by": fields["uploaded_by"],
            "status": "active",
        }
        await self._audit(ctx, action="attachment.upload", object_type="base_attachment", object_id=rec.id,
                          after={k: v for k, v in meta.items() if k != "cloud_link"}, request_id=request_id)
        return meta

    async def get_attachment_download(self, tenant_code: str | None, attachment_id: str,
                                      user_ctx: Mapping[str, Any] | None, *,
                                      request_id: str | None = None) -> dict[str, Any]:
        ctx = await self._resolve(tenant_code, user_ctx, request_id=request_id)
        table = await self._entity_table(ctx, "base_attachment")
        rec = await self._call(ctx.adapter.get_record(ctx.adapter_ctx, table, str(attachment_id)))
        fields = dict(rec.fields or {})
        if fields.get("status") != "active" or fields.get("record_status") in ("cancelled", "voided"):
            raise AppError(ErrorCode.NOT_FOUND, "附件不存在或已失效", 404)
        uploader = str(fields.get("uploaded_by") or "")
        self._require_business_access(ctx, fields.get("business_type"), uploader=uploader)
        claimed = ctx.user.get("form_code")
        if claimed:
            claimed_form = self._form_def(ctx, str(claimed))
            if claimed_form.get("entity") != fields.get("business_type"):
                raise AppError(ErrorCode.FORBIDDEN, "表单令牌与表单不匹配", 403,
                               {"token_form_code": claimed,
                                "business_type": fields.get("business_type")})
            self._require_roles(ctx, _form_roles(claimed_form))
        await self._enforce_business_scope(ctx, fields.get("business_type"), fields.get("business_id"))
        cloud = fields.get("cloud_link")
        if not isinstance(cloud, str) or not cloud:
            raise AppError(ErrorCode.NOT_FOUND, "附件文件不存在", 404)
        path = Path(cloud)
        if not path.is_absolute():
            path = self.upload_root / path
        root = self.upload_root.resolve()
        try:
            resolved = path.resolve()
        except OSError as exc:
            raise AppError(ErrorCode.NOT_FOUND, "附件文件不存在", 404) from exc
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise AppError(ErrorCode.NOT_FOUND, "附件文件不存在", 404)
        filename = str(fields.get("filename") or resolved.name)
        mime = str(fields.get("mime") or "application/octet-stream")
        await self._audit(ctx, action="attachment.download", object_type="base_attachment",
                          object_id=rec.id, request_id=request_id,
                          after={"filename": filename, "business_type": fields.get("business_type"),
                                 "business_id": fields.get("business_id"),
                                 "field_code": fields.get("field_code"), "sha256": fields.get("sha256")})
        return {
            "path": resolved,
            "filename": filename,
            "mime": mime,
            "size_bytes": fields.get("size_bytes"),
            "sha256": fields.get("sha256"),
            "attachment_id": rec.id,
            "record": fields,
        }

    # -- meta endpoints --------------------------------------------------
    async def get_manifest_meta(self, tenant_code: str | None, user_ctx: Mapping[str, Any] | None, *,
                                request_id: str | None = None) -> dict[str, Any]:
        ctx = await self._resolve(tenant_code, user_ctx, request_id=request_id)
        all_forms = _list_items(ctx.definitions.get("forms"), "forms")
        forms: list[dict[str, Any]] = []
        allowed_entities: set[str] = set()
        for form in all_forms:
            allowed = _form_roles(form)
            if allowed and "*" not in allowed and not ctx.roles.intersection(allowed):
                continue
            fkey = form.get("key")
            if not fkey:
                continue
            installed = self._installed_definition(ctx, "form", str(fkey))
            hosted = bool(installed.get("hosted")) if isinstance(installed, dict) and installed.get("hosted") is not None \
                else bool(form.get("hosted", False))
            forms.append({
                "key": str(fkey),
                "name": form.get("name") or fkey,
                "entity": form.get("entity"),
                "action": form.get("action"),
                "roles": allowed or [],
                "hosted": hosted,
                "requires_server_validation": bool(form.get("requires_server_validation")),
            })
            if form.get("entity"):
                allowed_entities.add(str(form["entity"]))
        all_entities = _list_items(ctx.definitions.get("entities"), "entities")
        if all_forms:
            entity_items = [e for e in all_entities if e.get("key") in allowed_entities]
        else:
            entity_items = all_entities
        entities = [{
            "key": e.get("key"),
            "name": e.get("name") or e.get("label") or e.get("key"),
            "label": e.get("label") or e.get("name") or e.get("key"),
            "main_object": bool(e.get("main_object")),
        } for e in entity_items if e.get("key")]
        dictionaries = [{
            "code": d.get("code"),
            "label": d.get("label") or d.get("name") or d.get("code"),
            "items": len(d.get("items") or []),
        } for d in _list_items(ctx.definitions.get("dictionaries"), "dictionaries") if d.get("code")]
        role_defs = self._role_defs(ctx)
        roles = []
        for rkey in sorted(ctx.roles):
            definition = role_defs.get(rkey) or {}
            roles.append({
                "key": rkey,
                "name": definition.get("name") or rkey,
                "permissions": list(definition.get("permissions") or []),
                "data_scope": definition.get("data_scope") or {},
            })
        return {
            "tenant": {
                "id": ctx.tenant.id, "tenant_code": ctx.tenant.tenant_code, "name": ctx.tenant.name,
                "platform": ctx.tenant.platform, "timezone": ctx.tenant.timezone,
                "locale": ctx.tenant.locale, "status": ctx.tenant.status,
            },
            "pack": {
                "pack_id": ctx.pack.pack_id, "version": ctx.pack.version,
                "pack_version": ctx.pack.version, "name": ctx.pack.name,
                "binding_status": ctx.binding.binding_status,
            },
            "user": {
                "user_id": ctx.user.get("user_id"),
                "name": ctx.user.get("name") or ctx.user.get("user_id"),
                "roles": sorted(ctx.roles),
            },
            "entities": entities,
            "forms": forms,
            "dictionaries": dictionaries,
            "roles": roles,
        }

    async def get_dictionary_items(self, tenant_code: str | None, dict_code: str,
                                   user_ctx: Mapping[str, Any] | None, *,
                                   request_id: str | None = None) -> dict[str, Any]:
        ctx = await self._resolve(tenant_code, user_ctx, request_id=request_id)
        dict_defs = self._dictionary_defs(ctx)
        definition = dict_defs.get(dict_code)
        items: list[dict[str, Any]] = []
        source = "definition"
        try:
            table = await self._entity_table(ctx, "base_dictionary_item")
            page = await self._call(ctx.adapter.list_records(
                ctx.adapter_ctx, table, QuerySpec(filters={"dict_code": dict_code}, limit=500)))
            for rec in page.items:
                f = dict(rec.fields or {})
                if f.get("status", "active") != "active":
                    continue
                code = f.get("item_code")
                if code is None:
                    continue
                items.append({"code": code, "value": code,
                              "label": f.get("item_label") or code, "sort": f.get("sort", 0)})
            if items:
                source = "base_dictionary_item"
        except AppError as exc:
            if exc.status_code != 404:
                raise
        if not items and definition is not None:
            for idx, item in enumerate(definition.get("items") or []):
                if not isinstance(item, Mapping):
                    continue
                code = item.get("code") or item.get("value")
                if code is None:
                    continue
                items.append({"code": code, "value": code,
                              "label": item.get("label") or item.get("name") or code,
                              "sort": item.get("sort", idx + 1)})
        if definition is None and source == "definition":
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('字典不存在: {0}', dict_code), 404, {"dict_code": dict_code})
        items.sort(key=lambda x: (x.get("sort") if isinstance(x.get("sort"), (int, float)) else 0, str(x.get("code"))))
        return {
            "dict_code": dict_code,
            "label": (definition or {}).get("label") or (definition or {}).get("name") or dict_code,
            "items": items,
            "source": source,
        }

    async def get_work_calendar(self, tenant_code: str | None, user_ctx: Mapping[str, Any] | None, *,
                                start_date: str | None = None, end_date: str | None = None,
                                limit: int = 200, request_id: str | None = None) -> dict[str, Any]:
        ctx = await self._resolve(tenant_code, user_ctx, request_id=request_id)
        items: list[dict[str, Any]] = []
        size = min(max(int(limit or 200), 1), 1000)
        try:
            table = await self._entity_table(ctx, "base_work_calendar")
            records = await self._list_all_records(ctx, table)
            for rec in records:
                f = dict(rec.fields or {})
                day = str(f.get("date") or "")
                if start_date and day and day < str(start_date):
                    continue
                if end_date and day and day > str(end_date):
                    continue
                items.append({
                    "record_id": rec.id, "date": f.get("date"), "is_workday": f.get("is_workday"),
                    "shift_code": f.get("shift_code"), "start_time": f.get("start_time"),
                    "end_time": f.get("end_time"), "available_hours": f.get("available_hours"),
                    "dept_id": f.get("dept_id"), "equipment_id": f.get("equipment_id"),
                    "note": f.get("note"),
                })
        except AppError as exc:
            if exc.status_code != 404:
                raise
        items.sort(key=lambda x: str(x.get("date") or ""))
        items = items[:size]
        return {"tenant_code": ctx.tenant.tenant_code, "items": items, "count": len(items)}

    def _require_lookup_access(self, ctx: _Ctx, entity: str) -> None:
        forms = [f for f in _list_items(ctx.definitions.get("forms"), "forms")
                 if f.get("entity") == entity]
        if not forms:
            raise AppError(ErrorCode.FORBIDDEN, "当前角色无权查询该实体", 403,
                           {"entity": entity, "roles": sorted(ctx.roles)})
        claimed = ctx.user.get("form_code")
        if claimed:
            claimed_form = next(
                (f for f in _list_items(ctx.definitions.get("forms"), "forms")
                 if f.get("key") == claimed),
                None,
            )
            if claimed_form is None or claimed_form.get("entity") != entity:
                raise AppError(ErrorCode.FORBIDDEN, "表单令牌与查询实体不匹配", 403,
                               {"form_code": claimed, "entity": entity})
        for form in forms:
            allowed = _form_roles(form)
            if not allowed or "*" in allowed or ctx.roles.intersection(allowed):
                return
        raise AppError(ErrorCode.FORBIDDEN, "当前角色无权查询该实体", 403,
                       {"entity": entity, "roles": sorted(ctx.roles)})

    @staticmethod
    def _scope_match_value(value: Any) -> str | None:
        if isinstance(value, Mapping):
            value = value.get("id") or value.get("user_id") or value.get("value")
        if value is None:
            return None
        return str(value)

    def _apply_data_scope(self, ctx: _Ctx, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not records:
            return records
        role_defs = self._role_defs(ctx)
        scopes: list[Mapping[str, Any]] = []
        for rkey in ctx.roles:
            definition = role_defs.get(rkey) or {}
            raw = definition.get("data_scope")
            if isinstance(raw, Mapping):
                scopes.append(raw)
        if any(str(scope.get("type") or "").lower() in ("all", "*") for scope in scopes):
            return records
        uid = str(ctx.user.get("user_id") or "")
        own_fields = ("owner", "assignee", "created_by", "uploaded_by", "applicant")
        group_fields = ("dept", "dept_id", "department", "department_id", "group", "group_id", "team", "team_id")
        participated_fields = ("participants", "members", "owner", "assignee", "created_by", "applicant")
        matched_ids: set[int] = set()
        recognized = False
        for scope in scopes:
            stype = str(scope.get("type") or "").lower()
            explicit_fields = scope.get("fields") or scope.get("field")
            if isinstance(explicit_fields, str):
                explicit_fields = [explicit_fields]
            if stype == "own":
                recognized = True
                fields = list(explicit_fields) if isinstance(explicit_fields, list) and explicit_fields else list(own_fields)
                for idx, rec in enumerate(records):
                    if any(self._scope_match_value(rec.get(fname)) == uid for fname in fields):
                        matched_ids.add(idx)
            elif stype in ("dept", "group", "department", "team"):
                recognized = True
                user_values = {
                    str(ctx.user.get(key)) for key in (
                        "dept", "dept_id", "department", "department_id", "group", "group_id", "team", "team_id",
                    ) if ctx.user.get(key) not in (None, "")
                }
                if not user_values:
                    continue
                fields = list(explicit_fields) if isinstance(explicit_fields, list) and explicit_fields else list(group_fields)
                for idx, rec in enumerate(records):
                    if any(self._scope_match_value(rec.get(fname)) in user_values for fname in fields):
                        matched_ids.add(idx)
            elif stype == "participated":
                recognized = True
                fields = list(explicit_fields) if isinstance(explicit_fields, list) and explicit_fields else list(participated_fields)
                for idx, rec in enumerate(records):
                    for fname in fields:
                        raw_value = rec.get(fname)
                        values = raw_value if isinstance(raw_value, (list, tuple, set)) else [raw_value]
                        if any(self._scope_match_value(item) == uid for item in values):
                            matched_ids.add(idx)
                            break
            # Unknown/external scopes fail closed and grant nothing.
        if not recognized:
            return []
        return [rec for idx, rec in enumerate(records) if idx in matched_ids]

    async def lookup_entity(self, tenant_code: str | None, entity: str,
                            user_ctx: Mapping[str, Any] | None, *, field: str | None = None,
                            value: Any = None, query: str | None = None, limit: int = 20,
                            request_id: str | None = None) -> dict[str, Any]:
        ctx = await self._resolve(tenant_code, user_ctx, request_id=request_id)
        if not entity or not isinstance(entity, str):
            raise AppError(ErrorCode.VALIDATION_ERROR, "缺少实体编码", 422)
        self._require_lookup_access(ctx, entity)
        table = await self._entity_table(ctx, entity)
        size = max(1, min(int(limit or 20), 50))
        raw_records = await self._list_all_records(ctx, table)
        records = [record_to_dict(rec) for rec in raw_records]
        if field and value is not None:
            records = [rec for rec in records if _eq_values(rec.get(field), value)]
        if query:
            needle = str(query).strip().lower()
            if needle:
                records = [rec for rec in records if any(
                    needle in str(v).lower()
                    for k, v in rec.items() if k != "record_id" and v is not None)]
        records = self._apply_data_scope(ctx, records)
        total = len(records)
        items = records[:size]
        return {"entity": entity, "items": items, "records": items, "total": total, "limit": size}

    # -- dashboards ------------------------------------------------------
    async def _eval_widget(self, ctx: _Ctx, widget: Mapping[str, Any]) -> dict[str, Any]:
        wtype = widget.get("type") or "table"
        title = widget.get("title") or widget.get("name") or widget.get("key") or wtype
        query = widget.get("query") if isinstance(widget.get("query"), Mapping) else widget
        entity = widget.get("entity") or query.get("entity")
        group_by = _normalize_group_by(query.get("group_by") or widget.get("group_by"))
        out: dict[str, Any] = {"title": title, "type": wtype, "entity": entity}
        if not entity:
            out["data"] = [] if group_by else {}
            return out
        try:
            table = await self._entity_table(ctx, str(entity))
        except AppError:
            out["data"] = [] if group_by else {}
            out["error"] = "entity_table_not_found"
            return out
        page = await self._call(ctx.adapter.list_records(ctx.adapter_ctx, table, QuerySpec(limit=5000)))
        records = [record_to_dict(rec) for rec in page.items]
        filters = query.get("filters") or widget.get("filters") or []
        if isinstance(filters, Mapping):
            filters = [{"field": key, "op": "eq", "value": val} for key, val in filters.items()]
        if isinstance(filters, list):
            today_local = to_tenant_local(
                datetime.now(timezone.utc), getattr(ctx.tenant, "timezone", None),
            ).date()
            records = [rec for rec in records
                       if all(_match_filter(rec, flt, today=today_local)
                              for flt in filters if isinstance(flt, Mapping))]
        records = self._apply_data_scope(ctx, records)
        aggregates = query.get("aggregates") or widget.get("aggregates")
        if not isinstance(aggregates, list) or not aggregates:
            aggregates = [{"field": "record_id", "op": "count", "alias": "count"}]
        buckets: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
        for rec in records:
            key = tuple(rec.get(g) for g in group_by)
            buckets.setdefault(key, []).append(rec)

        def agg_value(rows: list[dict[str, Any]], agg: Mapping[str, Any]) -> Any:
            op = str(agg.get("op") or "count").strip().lower()
            field = agg.get("field")
            values = [row.get(field) for row in rows] if field else []
            if op == "count":
                if field and field not in ("record_id", "id", "*"):
                    return sum(1 for value in values if value is not None)
                return len(rows)
            if op in ("count_distinct", "distinct_count"):
                return len({str(value) for value in values if value is not None})
            numeric = [num for num in (_to_number(value) for value in values) if num is not None]
            if op == "sum":
                return sum(numeric)
            if op in ("avg", "average", "mean"):
                return (sum(numeric) / len(numeric)) if numeric else 0
            if op == "min":
                return min(numeric) if numeric else None
            if op == "max":
                return max(numeric) if numeric else None
            return len(rows)

        def build_row(rows: list[dict[str, Any]]) -> dict[str, Any]:
            row: dict[str, Any] = {}
            for agg in aggregates:
                if not isinstance(agg, Mapping):
                    continue
                field = agg.get("field") or "record_id"
                alias = agg.get("alias") or f"{agg.get('op') or 'count'}_{field}"
                row[str(alias)] = agg_value(rows, agg)
            return row

        if not group_by:
            out["data"] = build_row(records)
        else:
            data = []
            for key in sorted(buckets, key=lambda k: tuple(("" if v is None else str(v)) for v in k)):
                row = {group: key[idx] for idx, group in enumerate(group_by)}
                row.update(build_row(buckets[key]))
                data.append(row)
            out["data"] = data
        return out

    @staticmethod
    def _dashboard_cache_key(ctx: _Ctx, dashboard_code: str) -> str:
        scope = {key: ctx.user.get(key) for key in (
            "scope", "data_scope", "dept", "dept_id", "department", "department_id",
        ) if ctx.user.get(key) is not None}
        material = {
            "tenant_id": ctx.tenant.id,
            "pack_id": ctx.binding.pack_id,
            "pack_version": ctx.binding.pack_version,
            "dashboard_code": str(dashboard_code),
            "roles": sorted(ctx.roles),
            "user_id": str(ctx.user.get("user_id") or ""),
            "scope": scope,
        }
        encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @classmethod
    def configure_dashboard_cache(cls, *, redis_url: str = "", max_entries: int = 256,
                                  ttl_jitter: float = 0.2) -> None:
        cls._dashboard_cache_max_entries = max_entries
        cls._dashboard_store.configure(redis_url=redis_url, ttl_jitter=ttl_jitter,
                                       max_entries=max_entries)

    @classmethod
    def clear_dashboard_cache(cls) -> None:
        cls._dashboard_store.clear()

    @classmethod
    def dashboard_cache_stats(cls) -> dict[str, int]:
        return cls._dashboard_store.stats()

    @classmethod
    def _dashboard_cache_get(cls, key: str) -> dict[str, Any] | None:
        found, payload = cls._dashboard_store.get(key)
        return payload if found else None

    @classmethod
    def _dashboard_cache_peek(cls, key: str) -> dict[str, Any] | None:
        found, payload = cls._dashboard_store.peek(key)
        return payload if found else None

    @classmethod
    def _dashboard_cache_put(cls, key: str, payload: dict[str, Any], ttl: float) -> None:
        cls._dashboard_store.set_max_entries(cls._dashboard_cache_max_entries)
        cls._dashboard_store.set(key, payload, ttl)

    async def _build_dashboard_payload(self, ctx: _Ctx, dash: Mapping[str, Any],
                                       dashboard_code: str) -> dict[str, Any]:
        widgets = []
        for widget in dash.get("widgets") or []:
            if isinstance(widget, Mapping):
                widgets.append(await self._eval_widget(ctx, widget))
        return {
            "tenant_code": ctx.tenant.tenant_code,
            "dashboard": {
                "key": dash.get("key") or dashboard_code,
                "name": dash.get("name") or dashboard_code,
                "description": dash.get("description"),
            },
            "widgets": widgets,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    async def get_dashboard_data(self, tenant_code: str | None, dashboard_code: str,
                                 user_ctx: Mapping[str, Any] | None, *,
                                 request_id: str | None = None,
                                 use_cache: bool = True) -> dict[str, Any]:
        ctx = await self._resolve(tenant_code, user_ctx, request_id=request_id)
        dash = self._installed_definition(ctx, "dashboard", dashboard_code)
        if dash is None:
            for item in _list_items(ctx.definitions.get("dashboards"), "dashboards"):
                if item.get("key") == dashboard_code:
                    dash = dict(item)
                    break
        if dash is None:
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('看板不存在: {0}', dashboard_code), 404,
                           {"dashboard": dashboard_code})
        allowed = dash.get("roles") or dash.get("qa_roles") or dash.get("allowed_roles")
        if allowed:
            if isinstance(allowed, str):
                allowed = [allowed]
            allowed_roles = [str(role) for role in allowed if role]
            if allowed_roles and "*" not in allowed_roles and not ctx.roles.intersection(allowed_roles):
                raise AppError(ErrorCode.FORBIDDEN, "当前角色无权查看该看板", 403,
                               {"roles": sorted(ctx.roles), "allowed_roles": sorted(allowed_roles)})
        ttl = float(self.dashboard_cache_ttl or 0.0)
        if not (use_cache and ttl > 0):
            return await self._build_dashboard_payload(ctx, dash, str(dashboard_code))
        # 看板缓存流程：先按租户/用户/角色/范围隔离 key；未命中时用单飞锁保证同一 key 只聚合一次。
        cache_key = self._dashboard_cache_key(ctx, str(dashboard_code))
        cached = self._dashboard_cache_get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)
        async with self._dashboard_store.key_lock(cache_key):
            cached = self._dashboard_cache_peek(cache_key)
            if cached is not None:
                return copy.deepcopy(cached)
            payload = await self._build_dashboard_payload(ctx, dash, str(dashboard_code))
            self._dashboard_cache_put(cache_key, payload, ttl)
            return copy.deepcopy(payload)

    # -- QA -----------------------------------------------------------------
    async def check_qa_access(self, tenant_code: str | None, user_ctx: Mapping[str, Any] | None, *,
                              request_id: str | None = None) -> dict[str, Any]:
        ctx = await self._resolve(tenant_code, user_ctx, request_id=request_id)
        manifest = ctx.pack.manifest or {}
        raw = manifest.get("qa_roles")
        if raw is None and isinstance(manifest.get("qa"), Mapping):
            raw = manifest["qa"].get("roles")
        allowed: set[str] | None = None
        if raw:
            allowed = {str(role) for role in raw} if isinstance(raw, (list, tuple, set)) else {str(raw)}
        if allowed is not None:
            if "*" not in allowed and not ctx.roles.intersection(allowed):
                raise AppError(ErrorCode.FORBIDDEN, "当前角色无权使用 AI 问答", 403,
                               {"roles": sorted(ctx.roles), "allowed_roles": sorted(allowed)})
        else:
            role_defs = self._role_defs(ctx)
            has_permission = False
            for rkey in ctx.roles:
                perms = (role_defs.get(rkey) or {}).get("permissions") or []
                if any(str(p).lower() == "qa" or str(p).lower().startswith("qa.") for p in perms):
                    has_permission = True
                    break
            if not has_permission:
                raise AppError(ErrorCode.FORBIDDEN, "当前角色未开通 AI 问答权限", 403,
                               {"roles": sorted(ctx.roles)})
        return {
            "tenant_code": ctx.tenant.tenant_code,
            "user": {"user_id": ctx.user.get("user_id"), "roles": sorted(ctx.roles)},
            "available": False,
            "message": "AI 问答能力将在 P3 阶段提供",
        }
_erik_seal = "c19ASUJZV1hEEBhTGRACAAIGEFVCWVsQHRBYRERAQwofH1VCWVseSElK"
