# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""INIT7 initial data import: template, dry-run validation, batch import with compensation."""
from __future__ import annotations

import csv
import io
import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.base import AdapterContext, PlatformAdapter, PlatformError, QuerySpec, TableRef
from app.audit import write_runtime_audit
from app.constants import ACTIVE_BINDING_STATUSES
from app.db import utcnow
from app.errors import AppError, ErrorCode
from app.models import JobRunState, PackInstalledAsset, Tenant, TenantPackBinding
from app.v1.pack.base_tables import BASE_TABLE_MAP
from app.v1.pack.registry import PackRegistryService
from app import i18n as _i18n

MAX_IMPORT_ROWS = 1000
BATCH_SIZE = 100
MAX_REPORTED_ERRORS = 200
LIST_PAGE_SIZE = 500
LIST_SCAN_LIMIT = 200_000

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_TYPE_ALIASES = {
    "string": "string", "str": "string",
    "text": "text",
    "integer": "integer", "int": "integer",
    "decimal": "decimal", "float": "decimal", "number": "decimal",
    "boolean": "boolean", "bool": "boolean",
    "date": "date", "datetime": "datetime",
    "enum": "enum", "select": "enum", "single_select": "enum",
    "reference": "reference",
    "attachment": "attachment",
    "user": "user",
    "computed": "computed",
}


@dataclass
class _Ctx:
    tenant_id: int
    platform: str
    pack_id: str
    pack_version: str
    definitions: dict[str, Any]
    adapter: PlatformAdapter
    table_refs: dict[str, TableRef]


def _list_items(doc: Any, key: str) -> list[dict[str, Any]]:
    if isinstance(doc, dict):
        value = doc.get(key)
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []
    if isinstance(doc, list):
        return [item for item in doc if isinstance(item, dict)]
    return []


def _actor_id(actor: Any) -> str | None:
    if actor is None:
        return None
    if hasattr(actor, "username"):
        return str(actor.username)
    return str(actor)


def _canon(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        text = value.strip()
        return text if text else None
    if isinstance(value, float):
        return format(value, "g") if math.isfinite(value) else str(value)
    if isinstance(value, (int, Decimal)):
        return str(value)
    return str(value)


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, (list, tuple, dict, set, frozenset)) and len(value) == 0:
        return True
    return False


def _check_type(ftype: str, value: Any) -> bool:
    if ftype in ("string", "text"):
        return isinstance(value, str)
    if ftype == "integer":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        if isinstance(value, float):
            return math.isfinite(value) and value.is_integer()
        if isinstance(value, Decimal):
            return value.is_finite() and value == value.to_integral_value()
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return False
            try:
                int(text)
                return True
            except ValueError:
                try:
                    number = float(text)
                except ValueError:
                    return False
                return math.isfinite(number) and number.is_integer()
        return False
    if ftype == "decimal":
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float, Decimal)):
            try:
                return Decimal(str(value)).is_finite()
            except InvalidOperation:
                return False
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return False
            try:
                return Decimal(text).is_finite()
            except InvalidOperation:
                return False
        return False
    if ftype == "boolean":
        if isinstance(value, bool):
            return True
        if isinstance(value, int) and value in (0, 1):
            return True
        if isinstance(value, str):
            return value.strip().lower() in ("true", "false", "1", "0")
        return False
    if ftype == "date":
        if isinstance(value, datetime):
            return False
        if isinstance(value, date):
            return True
        if isinstance(value, str):
            text = value.strip()
            if not _DATE_RE.match(text):
                return False
            try:
                date.fromisoformat(text)
                return True
            except ValueError:
                return False
        return False
    if ftype == "datetime":
        if isinstance(value, datetime):
            return True
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return False
            try:
                datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
                return True
            except ValueError:
                return False
        return False
    if ftype == "reference":
        if isinstance(value, str):
            return True
        if isinstance(value, int) and not isinstance(value, bool):
            return True
        return False
    if ftype == "user":
        if isinstance(value, str):
            return True
        if isinstance(value, int) and not isinstance(value, bool):
            return True
        if isinstance(value, (list, tuple)):
            return all(isinstance(item, str) and item.strip() for item in value)
        return False
    if ftype == "attachment":
        if isinstance(value, (str, int, float, dict, list)):
            return True
        return False
    return True


def _enum_match(value: Any, options: list[Any]) -> bool:
    for option in options:
        if isinstance(option, bool) != isinstance(value, bool):
            continue
        if option == value:
            return True
    if isinstance(value, str):
        text = value.strip()
        return any(str(option).strip() == text for option in options)
    return False


def _platform_error(exc: PlatformError) -> AppError:
    return AppError(
        ErrorCode.PLATFORM_OPERATION_FAILED,
        exc.message or exc.code or "平台操作失败",
        502,
        {"platform_code": exc.code},
    )


class ImportService:
    """Initial import for one tenant: template, dry-run report, idempotent batch write."""

    def __init__(self, db: Session, adapter_factory=None):
        self.db = db
        self.adapter_factory = adapter_factory

    # --- resolution ---------------------------------------------------------
    def _get_adapter(self, platform: str):
        factory = self.adapter_factory
        if factory is None:
            from app.adapters.registry import get_adapter

            return get_adapter(platform)
        if not callable(factory):
            return factory
        try:
            adapter = factory(platform)
        except TypeError:
            adapter = factory()
        if isinstance(adapter, type):
            adapter = adapter(platform=platform)
        return adapter

    def _table_refs(self, tenant_id: int, binding: TenantPackBinding) -> dict[str, TableRef]:
        rows = (
            self.db.query(PackInstalledAsset)
            .filter(
                PackInstalledAsset.tenant_id == tenant_id,
                PackInstalledAsset.asset_type == "table",
                PackInstalledAsset.status == "active",
                PackInstalledAsset.pack_id == binding.pack_id,
                PackInstalledAsset.pack_version == binding.pack_version,
            )
            .all()
        )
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

    def _resolve(self, tenant_id: int) -> _Ctx:
        tenant = self.db.get(Tenant, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('租户不存在: {0}', tenant_id), 404)
        binding = (
            self.db.query(TenantPackBinding)
            .filter(
                TenantPackBinding.tenant_id == tenant_id,
                TenantPackBinding.binding_status.in_(ACTIVE_BINDING_STATUSES),
            )
            .order_by(TenantPackBinding.id.desc())
            .first()
        )
        if binding is None:
            raise AppError(ErrorCode.CONFLICT, "租户尚未绑定行业包", 409, {"tenant_id": tenant_id})
        if tenant.status == "frozen":
            raise AppError(
                ErrorCode.TENANT_FROZEN, "租户已冻结，禁止导入", 423,
                {"tenant_status": tenant.status},
            )
        if binding.binding_status in ("frozen", "switching"):
            raise AppError(
                ErrorCode.TENANT_FROZEN, _i18n.L('行业包绑定状态为 {0}，写入已冻结', binding.binding_status), 423,
                {"binding_status": binding.binding_status},
            )
        pack = PackRegistryService(self.db).get_pack(binding.pack_id, binding.pack_version)
        definitions = PackRegistryService.get_definitions(pack)
        if not definitions:
            raise AppError(
                ErrorCode.PACK_NOT_FOUND,
                f"pack {binding.pack_id}@{binding.pack_version} has no stored definitions", 404,
            )
        return _Ctx(
            tenant_id=tenant.id,
            platform=tenant.platform,
            pack_id=binding.pack_id,
            pack_version=binding.pack_version,
            definitions=definitions,
            adapter=self._get_adapter(tenant.platform),
            table_refs=self._table_refs(tenant.id, binding),
        )

    # --- definitions --------------------------------------------------------
    @staticmethod
    def _dict_codes(definitions: dict[str, Any]) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        for dictionary in _list_items(definitions.get("dictionaries"), "dictionaries"):
            code = dictionary.get("code")
            if not isinstance(code, str) or not code:
                continue
            codes: list[Any] = []
            for item in dictionary.get("items") or []:
                if isinstance(item, dict):
                    value = item.get("code") if item.get("code") is not None else item.get("value")
                    if value is not None:
                        codes.append(value)
                elif item is not None:
                    codes.append(item)
            out[code] = codes
        return out

    @staticmethod
    def _field_options(field: dict[str, Any], dict_codes: dict[str, list[Any]]) -> list[Any]:
        meta = field.get("meta") if isinstance(field.get("meta"), dict) else {}
        raw = field.get("options")
        if raw is None:
            raw = meta.get("options")
        if isinstance(raw, dict):
            if isinstance(raw.get("values"), (list, tuple)):
                raw = raw["values"]
            else:
                raw = list(raw.keys())
        options: list[Any] = []
        if isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, dict):
                    for key in ("value", "code", "key", "id"):
                        if item.get(key) is not None:
                            options.append(item[key])
                            break
                elif item is not None:
                    options.append(item)
        if not options:
            dict_code = meta.get("dict") or meta.get("dict_code") or field.get("dict_code") or field.get("dict")
            if isinstance(dict_code, str) and dict_code in dict_codes:
                options = list(dict_codes[dict_code])
        return options

    def _field_spec(self, field: dict[str, Any], dict_codes: dict[str, list[Any]]) -> dict[str, Any]:
        meta = field.get("meta") if isinstance(field.get("meta"), dict) else {}
        raw_type = str(field.get("type") or "string").strip().lower()
        ftype = _TYPE_ALIASES.get(raw_type, raw_type)
        ref = field.get("ref") or meta.get("ref")
        return {
            "key": field["key"],
            "label": field.get("label") or field.get("name") or field["key"],
            "type": ftype,
            "required": bool(field.get("required")),
            "unique": bool(field.get("unique") or meta.get("unique")),
            "options": self._field_options(field, dict_codes),
            "ref": ref if isinstance(ref, str) and ref.strip() else None,
            "meta": dict(meta),
        }

    def _entity_map(self, ctx: _Ctx) -> dict[str, dict[str, Any]]:
        dict_codes = self._dict_codes(ctx.definitions)
        out: dict[str, dict[str, Any]] = {}
        for ent in _list_items(ctx.definitions.get("entities"), "entities"):
            ekey = ent.get("key")
            if not isinstance(ekey, str) or not ekey:
                continue
            fields = []
            for raw_field in ent.get("fields") or []:
                if isinstance(raw_field, dict) and isinstance(raw_field.get("key"), str) and raw_field["key"]:
                    fields.append(self._field_spec(raw_field, dict_codes))
            out[ekey] = {
                "key": ekey,
                "name": ent.get("name") or ent.get("label") or ekey,
                "label": ent.get("label") or ent.get("name") or ekey,
                "main_object": bool(ent.get("main_object")),
                "fields": fields,
            }
        return out

    def _entity_def(self, ctx: _Ctx, entity: str) -> dict[str, Any]:
        emap = self._entity_map(ctx)
        ent = emap.get(entity)
        if ent is None:
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('实体不存在: {0}', entity), 404, {"entity": entity})
        return ent

    def _table_for(self, ctx: _Ctx, entity: str) -> TableRef:
        ref = ctx.table_refs.get(entity)
        if ref is None:
            for alias in (f"{ctx.pack_id.lower()}_{entity}", f"{ctx.pack_id}_{entity}"):
                ref = ctx.table_refs.get(alias)
                if ref is not None:
                    break
        if ref is None:
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('实体数据表不存在: {0}', entity), 404, {"entity": entity})
        return ref

    # --- public read API ----------------------------------------------------
    def list_entities(self, tenant_id: int) -> list[dict[str, Any]]:
        ctx = self._resolve(tenant_id)
        return list(self._entity_map(ctx).values())

    def template(self, tenant_id: int, entity: str, fmt: str = "json") -> dict[str, Any] | str:
        ctx = self._resolve(tenant_id)
        ent = self._entity_def(ctx, entity)
        columns = [f["key"] for f in ent["fields"]]
        target = (fmt or "json").strip().lower()
        if target == "json":
            return {
                "format": "json",
                "entity": ent["key"],
                "name": ent["name"],
                "label": ent["label"],
                "main_object": ent["main_object"],
                "columns": columns,
                "fields": ent["fields"],
            }
        if target == "csv":
            buf = io.StringIO(newline="")
            writer = csv.writer(buf, lineterminator="\n")
            writer.writerow(columns)
            return buf.getvalue()
        raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('不支持的模板格式: {0}', fmt), 422,
                       {"errors": {"format": "must be json or csv"}})

    # --- validation ---------------------------------------------------------
    async def _list_values(self, ctx: _Ctx, table: TableRef, field_key: str) -> tuple[set[str], bool]:
        """Read all existing values of ``field_key`` across pages; returns (values, truncated)."""
        values: set[str] = set()
        cursor: str | None = None
        scanned = 0
        while True:
            remaining = LIST_SCAN_LIMIT - scanned
            if remaining <= 0:
                return values, cursor is not None
            actx = AdapterContext(tenant_id=ctx.tenant_id, platform=ctx.platform, request_id="import:dry-run")
            try:
                page = await ctx.adapter.list_records(
                    actx, table, QuerySpec(limit=min(LIST_PAGE_SIZE, remaining), cursor=cursor),
                )
            except PlatformError as exc:
                raise _platform_error(exc) from exc
            for rec in page.items:
                canon = _canon((rec.fields or {}).get(field_key))
                if canon is not None:
                    values.add(canon)
            scanned += len(page.items)
            next_cursor = getattr(page, "next_cursor", None)
            if not next_cursor or next_cursor == cursor or not page.items:
                return values, False
            cursor = next_cursor

    async def _validate(self, ctx: _Ctx, entity: str, rows: Any) -> dict[str, Any]:
        if not isinstance(rows, list) or not rows:
            raise AppError(ErrorCode.VALIDATION_ERROR, "导入数据不能为空", 422,
                           {"errors": {"rows": "must be a non-empty list of objects"}})
        if len(rows) > MAX_IMPORT_ROWS:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('单次导入最多 {0} 行', MAX_IMPORT_ROWS), 422,
                           {"errors": {"rows": f"max {MAX_IMPORT_ROWS} rows"}, "total": len(rows)})
        for idx, row in enumerate(rows, 1):
            if not isinstance(row, dict):
                raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('第 {0} 行必须为对象', idx), 422,
                               {"errors": {"rows": f"row {idx} must be an object"}, "row": idx})

        emap = self._entity_map(ctx)
        entity_def = emap.get(entity)
        if entity_def is None:
            raise AppError(ErrorCode.NOT_FOUND, _i18n.L('实体不存在: {0}', entity), 404, {"entity": entity})
        fields = {f["key"]: f for f in entity_def["fields"]}
        table = self._table_for(ctx, entity)

        errors: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        verified_refs: dict[str, tuple[str, str]] = {}
        for fkey, spec in fields.items():
            ref = spec.get("ref")
            if not ref:
                continue
            target_entity, _, target_field = ref.partition(".")
            target_entity = target_entity.strip()
            target_field = target_field.strip()
            reason = None
            if target_entity.startswith("base_"):
                base_spec = BASE_TABLE_MAP.get(target_entity)
                target_def = emap.get(target_entity)
                known_fields = ({f.key for f in base_spec.fields} if base_spec else set()) | (
                    {f["key"] for f in target_def["fields"]} if target_def else set()
                )
                if not target_entity or not target_field:
                    reason = "引用格式无效（应为 实体.字段）"
                elif not known_fields:
                    reason = "引用目标实体不存在"
                elif target_field not in known_fields:
                    reason = "引用目标字段不存在"
                elif ctx.table_refs.get(target_entity) is None:
                    reason = "引用目标数据表未安装"
            elif target_entity not in emap:
                reason = "引用目标实体不存在"
            elif not target_field or target_field not in {f["key"] for f in emap[target_entity]["fields"]}:
                reason = "引用目标字段不存在"
            elif ctx.table_refs.get(target_entity) is None:
                reason = "引用目标数据表未安装"
            if reason:
                warnings.append({
                    "code": "REF_UNVERIFIED", "field": fkey, "ref": ref,
                    "message": f"{reason}，跳过引用校验: {ref}",
                })
                continue
            verified_refs[fkey] = (target_entity, target_field)

        existing_values: dict[tuple[str, str], set[str]] = {}
        wanted: set[tuple[str, str, str]] = set()
        for fkey, spec in fields.items():
            if spec["unique"]:
                wanted.add((entity, fkey, entity))
        for fkey, (target_entity, target_field) in verified_refs.items():
            wanted.add((target_entity, target_field, target_entity))
        for target_entity, target_field, _ in wanted:
            key = (target_entity, target_field)
            if key in existing_values:
                continue
            target_table = table if target_entity == entity else ctx.table_refs[target_entity]
            values, truncated = await self._list_values(ctx, target_table, target_field)
            existing_values[key] = values
            if truncated:
                warnings.append({
                    "code": "SCAN_TRUNCATED", "field": target_field, "entity": target_entity,
                    "message": f"已有数据超过 {LIST_SCAN_LIMIT} 行，仅校验前 {LIST_SCAN_LIMIT} 行",
                })

        batch_values: dict[str, set[str]] = {}
        for row in rows:
            for fkey in fields:
                if fkey in row:
                    canon = _canon(row.get(fkey))
                    if canon is not None:
                        batch_values.setdefault(fkey, set()).add(canon)

        batch_unique: dict[tuple[str, str], int] = {}
        for idx, row in enumerate(rows, 1):
            for key in row:
                if key not in fields:
                    errors.append({
                        "row": idx, "field": str(key), "code": "UNKNOWN_FIELD",
                        "message": f"未知字段: {key}",
                    })
            for fkey, spec in fields.items():
                present = fkey in row
                value = row.get(fkey)
                if spec["required"] and (not present or _is_empty(value)):
                    errors.append({
                        "row": idx, "field": fkey, "code": "REQUIRED_MISSING",
                        "message": f"{spec['label']} 必填",
                    })
                    continue
                if _is_empty(value):
                    continue
                ftype = spec["type"]
                if ftype == "computed":
                    errors.append({
                        "row": idx, "field": fkey, "code": "READONLY_FIELD",
                        "message": f"{spec['label']} 为计算字段，禁止导入",
                    })
                    continue
                if ftype == "enum":
                    options = spec["options"]
                    if options:
                        if not _enum_match(value, options):
                            errors.append({
                                "row": idx, "field": fkey, "code": "INVALID_ENUM",
                                "message": f"{spec['label']} 取值必须为 {options} 之一",
                            })
                            continue
                    elif not isinstance(value, str):
                        errors.append({
                            "row": idx, "field": fkey, "code": "INVALID_TYPE",
                            "message": f"{spec['label']} 必须为字符串",
                        })
                        continue
                elif not _check_type(ftype, value):
                    errors.append({
                        "row": idx, "field": fkey, "code": "INVALID_TYPE",
                        "message": f"{spec['label']} 类型应为 {ftype}",
                    })
                    continue
                canon = _canon(value)
                if canon is None:
                    continue
                if spec["unique"]:
                    bkey = (fkey, canon)
                    if bkey in batch_unique:
                        errors.append({
                            "row": idx, "field": fkey, "code": "DUPLICATE_VALUE",
                            "message": f"{spec['label']} 与第 {batch_unique[bkey]} 行重复: {canon}",
                        })
                        continue
                    batch_unique[bkey] = idx
                    if canon in existing_values.get((entity, fkey), set()):
                        errors.append({
                            "row": idx, "field": fkey, "code": "DUPLICATE_VALUE",
                            "message": f"{spec['label']} 已存在: {canon}",
                        })
                        continue
                if ftype == "reference" and fkey in verified_refs:
                    target_entity, target_field = verified_refs[fkey]
                    allowed = existing_values.get((target_entity, target_field), set())
                    if target_entity == entity:
                        allowed = allowed | batch_values.get(target_field, set())
                    if canon not in allowed:
                        errors.append({
                            "row": idx, "field": fkey, "code": "INVALID_REFERENCE",
                            "message": f"{spec['label']} 引用不存在: {canon}",
                        })
                        continue

        valid_rows = len(rows) - len({e["row"] for e in errors})
        return {
            "valid": not errors,
            "entity": entity,
            "total": len(rows),
            "valid_rows": valid_rows,
            "errors": errors,
            "warnings": warnings,
        }

    def _audit(self, ctx: _Ctx, *, action: str, object_id: str, actor: str | None,
               after: dict[str, Any], result: str = "ok", reason: str | None = None) -> None:
        write_runtime_audit(
            self.db, action=action, object_type="tenant_import", tenant_id=ctx.tenant_id,
            actor_type="human" if actor else "system", actor_id=actor,
            object_id=object_id, after=after, pack_id=ctx.pack_id, pack_version=ctx.pack_version,
            result=result, reason=reason,
        )
        self.db.commit()

    async def _write_b12(self, ctx: _Ctx, *, job_id: int, entity: str, actor_id: str | None,
                         terminal: str, status: str, after: dict[str, Any],
                         reason: str | None = None) -> dict[str, Any]:
        """Best-effort B12 base_operation_log record for an import execution."""
        table = ctx.table_refs.get("base_operation_log")
        if table is None:
            return {"ok": False, "error": "base_operation_log 表未安装"}
        fields = {
            "actor_type": "human",
            "actor_id": actor_id or "",
            "platform": ctx.platform,
            "terminal": terminal or "api",
            "action": "import",
            "object_type": entity,
            "object_id": str(job_id),
            "before_json": None,
            "after_json": json.dumps(after, ensure_ascii=False, sort_keys=True, default=str),
            "request_id": f"import:{job_id}",
            "pack_id": ctx.pack_id,
            "pack_version": ctx.pack_version,
            "related_approval_id": "",
            "business_no": "",
            "result": "success" if status == "succeeded" else "failed",
            "reason": reason[:500] if reason else None,
            "created_at": utcnow().isoformat(),
        }
        actx = AdapterContext(tenant_id=ctx.tenant_id, platform=ctx.platform, request_id=f"import:{job_id}")
        try:
            rec = await ctx.adapter.create_record(actx, table, fields)
        except Exception as exc:  # noqa: BLE001 - audit failure must not break import
            message = exc.message if isinstance(exc, (AppError, PlatformError)) else str(exc)
            return {"ok": False, "error": message or type(exc).__name__}
        return {"ok": True, "record_id": str(rec.id)}

    @staticmethod
    def _b12_outcome(summary: dict[str, Any], result: dict[str, Any]) -> None:
        if result.get("ok"):
            summary["b12_record_id"] = result.get("record_id")
        else:
            summary.setdefault("warnings", []).append(f"B12 审计写入失败: {result.get('error')}")

    async def dry_run(self, tenant_id: int, entity: str, rows: Any, actor: Any = None,
                      persist_audit: bool = True) -> dict[str, Any]:
        ctx = self._resolve(tenant_id)
        report = await self._validate(ctx, entity, rows)
        if persist_audit and actor is not None:
            self._audit(
                ctx, action="tenant.import.dry_run", object_id=f"{tenant_id}:{entity}",
                actor=_actor_id(actor),
                after={
                    "total": report["total"],
                    "valid_rows": report["valid_rows"],
                    "error_count": len(report["errors"]),
                },
                result="ok" if report["valid"] else "failed",
                reason=None if report["valid"] else ErrorCode.VALIDATION_ERROR,
            )
        return report

    # --- import -------------------------------------------------------------
    def _resolve_existing_job(self, row: JobRunState, job_key: str, key: str) -> dict[str, Any]:
        if row.job_key != job_key:
            raise AppError(
                ErrorCode.IDEMPOTENCY_CONFLICT, "幂等键已被其他导入请求使用", 409,
                {"idempotency_key": key},
            )
        if row.status in ("pending", "running"):
            raise AppError(
                ErrorCode.CONFLICT, "导入任务正在进行中", 409,
                {"job_id": row.id, "status": row.status},
            )
        summary = dict(row.payload_summary or {})
        summary.setdefault("job_id", row.id)
        summary.setdefault("idempotency_key", key)
        summary["status"] = "succeeded" if row.status == "succeeded" else (
            "failed" if row.status == "failed" else row.status
        )
        return summary

    def _finish_job(self, job_id: int, status: str, payload: dict[str, Any], error: str | None) -> None:
        job = self.db.get(JobRunState, job_id)
        if job is None:
            return
        job.status = status
        job.error = error
        job.last_run_at = utcnow()
        job.payload_summary = payload
        self.db.commit()

    async def import_rows(self, tenant_id: int, entity: str, rows: Any, idempotency_key: Any,
                          actor: Any, *, terminal: str = "api") -> dict[str, Any]:
        key = str(idempotency_key or "").strip()
        if not key:
            raise AppError(ErrorCode.VALIDATION_ERROR, "缺少幂等键 idempotency_key", 422)
        if not isinstance(entity, str) or not entity.strip():
            raise AppError(ErrorCode.VALIDATION_ERROR, "缺少实体编码 entity", 422)
        entity = entity.strip()
        job_key = f"import:{tenant_id}:{entity}"

        existing = self.db.query(JobRunState).filter(JobRunState.idempotency_key == key).first()
        if existing is not None:
            return self._resolve_existing_job(existing, job_key, key)

        ctx = self._resolve(tenant_id)
        actor_id = _actor_id(actor)
        job = JobRunState(
            tenant_id=tenant_id,
            job_key=job_key,
            run_id=uuid.uuid4().hex,
            idempotency_key=key,
            status="running",
            last_run_at=utcnow(),
            payload_summary={
                "entity": entity,
                "row_count": len(rows) if isinstance(rows, (list, tuple)) else None,
            },
        )
        self.db.add(job)
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            existing = self.db.query(JobRunState).filter(JobRunState.idempotency_key == key).first()
            if existing is None:
                raise
            return self._resolve_existing_job(existing, job_key, key)
        job_id = job.id

        try:
            report = await self._validate(ctx, entity, rows)
        except AppError as exc:
            self.db.rollback()
            payload: dict[str, Any] = {
                "job_id": job_id, "status": "failed", "entity": entity,
                "error": exc.message, "error_code": exc.code, "idempotency_key": key,
            }
            if isinstance(exc.details.get("errors"), list):
                payload["errors"] = exc.details["errors"][:MAX_REPORTED_ERRORS]
            b12 = await self._write_b12(
                ctx, job_id=job_id, entity=entity, actor_id=actor_id, terminal=terminal,
                status="failed",
                after={
                    "entity": entity,
                    "total": len(rows) if isinstance(rows, (list, tuple)) else None,
                    "created": 0, "idempotency_key": key, "status": "failed",
                    "error": exc.message, "error_code": exc.code,
                },
                reason=f"{exc.code}: {exc.message}",
            )
            self._b12_outcome(payload, b12)
            self._finish_job(job_id, "failed", payload, exc.message)
            self._audit(
                ctx, action="tenant.import", object_id=f"{tenant_id}:{entity}", actor=actor_id,
                after={"job_id": job_id, "status": "failed", "error_code": exc.code},
                result="failed", reason=exc.code,
            )
            raise

        if not report["valid"]:
            errors = report["errors"]
            summary = {
                "job_id": job_id, "status": "failed", "entity": entity,
                "total": report["total"], "valid_rows": report["valid_rows"],
                "error_count": len(errors), "errors": errors[:MAX_REPORTED_ERRORS],
                "idempotency_key": key,
            }
            b12 = await self._write_b12(
                ctx, job_id=job_id, entity=entity, actor_id=actor_id, terminal=terminal,
                status="failed",
                after={
                    "entity": entity, "total": report["total"], "created": 0,
                    "valid_rows": report["valid_rows"], "error_count": len(errors),
                    "errors": errors[:MAX_REPORTED_ERRORS], "idempotency_key": key,
                    "status": "failed",
                },
                reason=f"{ErrorCode.VALIDATION_ERROR}: 导入校验失败",
            )
            self._b12_outcome(summary, b12)
            self._finish_job(job_id, "failed", summary, "导入校验失败")
            self._audit(
                ctx, action="tenant.import", object_id=f"{tenant_id}:{entity}", actor=actor_id,
                after={
                    "job_id": job_id, "status": "failed", "total": report["total"],
                    "valid_rows": report["valid_rows"], "error_count": len(errors),
                },
                result="failed", reason=ErrorCode.VALIDATION_ERROR,
            )
            raise AppError(
                ErrorCode.VALIDATION_ERROR, "导入校验失败", 422,
                {
                    "job_id": job_id, "errors": errors[:MAX_REPORTED_ERRORS],
                    "total": report["total"], "valid_rows": report["valid_rows"],
                    "error_count": len(errors),
                },
            )

        table = self._table_for(ctx, entity)
        request_id = f"import:{job_id}"
        created: list[str] = []
        try:
            for start in range(0, len(rows), BATCH_SIZE):
                for offset, row in enumerate(rows[start:start + BATCH_SIZE]):
                    idx = start + offset
                    actx = AdapterContext(
                        tenant_id=tenant_id, platform=ctx.platform, request_id=request_id,
                        idempotency_key=f"{key}:{idx}",
                    )
                    rec = await ctx.adapter.create_record(actx, table, dict(row))
                    created.append(str(rec.id))
        except Exception as exc:  # noqa: BLE001 - compensated and surfaced as AppError
            self.db.rollback()
            compensated = 0
            orphans: list[dict[str, Any]] = []
            del_ctx = AdapterContext(tenant_id=tenant_id, platform=ctx.platform, request_id=request_id)
            for idx in range(len(created) - 1, -1, -1):
                rid = created[idx]
                try:
                    await ctx.adapter.delete_record(del_ctx, table, rid)
                    compensated += 1
                except Exception as derr:  # noqa: BLE001 - orphan is reported to caller
                    orphans.append({"row": idx + 1, "record_id": rid, "error": str(derr)})
            message = exc.message if isinstance(exc, (AppError, PlatformError)) else str(exc)
            code = exc.code if isinstance(exc, AppError) else ErrorCode.PLATFORM_OPERATION_FAILED
            status = (exc.status_code or 502) if isinstance(exc, AppError) else 502
            payload = {
                "job_id": job_id, "status": "failed", "entity": entity, "total": len(rows),
                "created": len(created), "compensated": compensated, "orphans": orphans,
                "error": message, "error_code": code, "idempotency_key": key,
            }
            b12 = await self._write_b12(
                ctx, job_id=job_id, entity=entity, actor_id=actor_id, terminal=terminal,
                status="failed",
                after={
                    "entity": entity, "total": len(rows), "created": len(created),
                    "compensated": compensated, "orphans": orphans,
                    "idempotency_key": key, "status": "failed",
                    "error": message, "error_code": code,
                },
                reason=f"{code}: {message}",
            )
            self._b12_outcome(payload, b12)
            self._finish_job(job_id, "failed", payload, f"导入失败: {message}")
            self._audit(
                ctx, action="tenant.import", object_id=f"{tenant_id}:{entity}", actor=actor_id,
                after={
                    "job_id": job_id, "status": "failed", "created": len(created),
                    "compensated": compensated, "orphans": orphans,
                },
                result="failed", reason=code,
            )
            details: dict[str, Any] = {
                "job_id": job_id, "created": len(created),
                "compensated": compensated, "orphans": orphans,
            }
            if payload.get("warnings"):
                details["warnings"] = payload["warnings"]
            if isinstance(exc, AppError):
                details = {**exc.details, **details}
            raise AppError(code, _i18n.L('导入失败: {0}', message), status, details) from exc

        summary = {
            "job_id": job_id, "status": "succeeded", "entity": entity,
            "total": len(rows), "created": len(created),
            "record_ids": created, "idempotency_key": key,
        }
        b12 = await self._write_b12(
            ctx, job_id=job_id, entity=entity, actor_id=actor_id, terminal=terminal,
            status="succeeded",
            after={
                "entity": entity, "total": len(rows), "created": len(created),
                "idempotency_key": key, "status": "succeeded",
            },
        )
        self._b12_outcome(summary, b12)
        self._finish_job(job_id, "succeeded", summary, None)
        self._audit(
            ctx, action="tenant.import", object_id=f"{tenant_id}:{entity}", actor=actor_id,
            after={
                "job_id": job_id, "entity": entity, "status": "succeeded",
                "total": len(rows), "created": len(created), "idempotency_key": key,
            },
            result="ok",
        )
        return summary
_erik_seal = "PBAPBg0WGBcLX1ccVl9NT01JXxoNFhRfUl8XCwsPDEVQUBoNFhRRBwYF"
