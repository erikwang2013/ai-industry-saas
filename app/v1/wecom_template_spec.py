# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""WeCom template manifest checklist builder + text renderer."""
from __future__ import annotations

import json
from typing import Any

from app.db import utcnow
from app.v1.pack.base_tables import BASE_TABLE_MAP, BASE_TABLE_SPECS
from app.v1.pack.manifest import json_safe, platform_table_name
from app.v1.pack.registry import PackRegistryService
from app.v1.tenants import serialize_tenant

WECOM_TYPE_HINTS = {
    "string": "文本（单行）", "text": "多行文本", "integer": "数字（整数）",
    "decimal": "数字（小数/金额）", "boolean": "复选框", "date": "日期",
    "datetime": "日期时间", "enum": "单选", "user": "成员",
    "reference": "关联记录/文本", "attachment": "附件", "json": "多行文本",
}
MANAGED_MARK = {"managed_by": "service", "takeover": True, "source": "wecom_template"}
INSTRUCTIONS = [
    "1. 在企业微信智能表格中按 tables 清单创建数据表，表名建议与模板 name 一致。",
    "2. 按每张表 fields 清单添加字段，类型参考 type / wecom_type；required、unique、options、ref 需保持一致。",
    "3. 可选：按 views / forms 清单创建视图与收集表；未创建时由服务端托管表单兜底。",
    "4. 从企微智能表格复制实际 table_id、field_id（以及可选 view_id、form_id），按 mapping_format 填写映射 JSON。",
    "5. 提交映射 JSON 做 dry-run 校验，compatible=true 后使用 confirm_token 与幂等键确认接管。",
    "6. 接管后资源写入 PackInstalledAsset / PackInstalledDefinition / TenantPackBinding，并标记 managed_by=service，纳入适配器读写与 drift/health 巡检。",
]
MAPPING_FORMAT = {
    "description": "tables 中 required=true 的表及其全部字段必须提供；base 表与 views/forms 可选。字段 label/type/name 若填写则必须与模板一致。",
    "example": {
        "tables": {
            "<table_key>": {
                "table_id": "<企微 table_id>",
                "name": "<表名，可选>",
                "fields": {
                    "<field_key>": {
                        "field_id": "<企微 field_id>",
                        "label": "<字段标题，可选，校验用>",
                        "type": "string",
                    },
                },
            },
        },
        "views": {"<view_key>": {"view_id": "<企微 view_id>", "table_key": "<table_key>"}},
        "forms": {"<form_key>": {"form_id": "<企微 form_id>", "table_key": "<table_key>"}},
    },
}


def as_list(doc: Any, key: str) -> list:
    if isinstance(doc, dict):
        items = doc.get(key)
        return items if isinstance(items, list) else []
    return doc if isinstance(doc, list) else []


def as_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def norm_text(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def actor_id(actor: Any) -> str:
    if actor is None:
        return "system"
    if isinstance(actor, str):
        return actor.strip() or "system"
    return str(getattr(actor, "username", "") or "system")


def field_entry(doc: dict[str, Any]) -> dict[str, Any]:
    key = str(doc["key"])
    label = str(doc.get("label") or doc.get("name") or key)
    ftype = str(doc.get("type") or "string")
    required = bool(doc.get("required"))
    unique = bool(doc.get("unique"))
    options = list(doc.get("options") or []) if isinstance(doc.get("options"), list) else []
    desc = doc.get("description") or (
        f"{label}，类型 {ftype}" + ("，必填" if required else "") + ("，唯一" if unique else "")
    )
    return {
        "key": key, "label": label, "type": ftype,
        "wecom_type": WECOM_TYPE_HINTS.get(ftype, "文本"),
        "required": required, "unique": unique, "options": options,
        "ref": doc.get("ref"), "description": str(desc),
    }


def form_field_keys(form: dict[str, Any]) -> list[str]:
    out: list[str] = []
    raw = form.get("fields")
    for item in raw if isinstance(raw, list) else []:
        key = item if isinstance(item, str) else (item.get("key") if isinstance(item, dict) else None)
        if isinstance(key, str) and key:
            out.append(key)
    return out


def build_template_document(tenant, pack) -> dict[str, Any]:
    definitions = PackRegistryService.get_definitions(pack)
    tables: list[dict[str, Any]] = []
    table_index: dict[str, dict[str, Any]] = {}
    for spec in BASE_TABLE_SPECS:
        fields = [
            field_entry({"key": f.key, "label": f.label, "type": f.type,
                         "description": f"{f.label}（通用基础表字段）"})
            for f in spec.fields
        ]
        doc = {
            "key": spec.key, "name": spec.name, "label": spec.label, "kind": "base",
            "required": False,
            "description": f"通用基础表：{spec.label}（按需创建，创建后需映射全部字段）",
            "fields": fields,
        }
        tables.append(doc)
        table_index[spec.key] = doc
    pack_table_keys: list[str] = []
    for ent in as_list(definitions.get("entities"), "entities"):
        if not isinstance(ent, dict) or not ent.get("key"):
            continue
        ekey = str(ent["key"])
        label = str(ent.get("label") or ent.get("name") or ekey)
        raw_fields = [f for f in (ent.get("fields") or []) if isinstance(f, dict) and f.get("key")]
        field_docs = [field_entry(f) for f in raw_fields]
        if ekey in BASE_TABLE_MAP and ekey in table_index:
            existing = table_index[ekey]
            seen = {f["key"] for f in existing["fields"]}
            existing["fields"].extend(f for f in field_docs if f["key"] not in seen)
            continue
        doc = {
            "key": ekey, "name": platform_table_name(pack.pack_id, ekey),
            "label": label, "kind": "pack", "required": True,
            "description": str(ent.get("description") or f"行业包业务表：{label}（{ekey}）"),
            "fields": field_docs,
        }
        tables.append(doc)
        table_index[ekey] = doc
        pack_table_keys.append(ekey)
    views: list[dict[str, Any]] = []
    forms: list[dict[str, Any]] = []
    for raw in as_list(definitions.get("forms"), "forms"):
        if not isinstance(raw, dict) or not raw.get("key"):
            continue
        fkey = str(raw["key"])
        entity = str(raw.get("entity") or "")
        name = str(raw.get("name") or fkey)
        fkeys = form_field_keys(raw)
        views.append({
            "key": fkey, "table_key": entity, "entity": entity, "name": name, "label": name,
            "required": False, "fields": fkeys,
            "description": f"数据表 {entity} 的视图（对应表单 {fkey}）",
        })
        req_fields = raw.get("required")
        forms.append({
            "key": fkey, "table_key": entity, "entity": entity, "name": name, "label": name,
            "fields": fkeys, "required_fields": req_fields if isinstance(req_fields, list) else [],
            "action": raw.get("action"), "roles": list(raw.get("roles") or []),
            "requires_server_validation": bool(raw.get("requires_server_validation")),
            "required": False,
            "description": f"数据表 {entity} 的收集表/表单（manifest 表单 {fkey}）",
        })
    required_tables = [t for t in tables if t["required"]]
    return json_safe({
        "platform": "wecom",
        "template_type": "wecom_smart_sheet_import",
        "tenant": serialize_tenant(tenant),
        "pack": {
            "pack_id": pack.pack_id, "version": pack.version,
            "name": pack.name, "checksum": pack.manifest_checksum,
        },
        "generated_at": utcnow().isoformat(),
        "instructions": INSTRUCTIONS,
        "mapping_format": MAPPING_FORMAT,
        "service_managed": {
            "owner": "service", "source": "wecom_template",
            "managed_asset_types": ["table", "field", "view", "form"],
            "control_plane_tables": [
                "erik_pack_installed_asset", "erik_pack_installed_definition",
                "erik_tenant_pack_binding", "erik_pack_operation_record",
            ],
        },
        "summary": {
            "tables": len(tables), "fields": sum(len(t["fields"]) for t in tables),
            "views": len(views), "forms": len(forms),
            "base_tables": sum(1 for t in tables if t["kind"] == "base"),
            "pack_tables": len(pack_table_keys),
            "required_tables": len(required_tables),
            "required_fields": sum(len(t["fields"]) for t in required_tables),
        },
        "tables": tables,
        "views": views,
        "forms": forms,
    })


def render_template_text(template: dict[str, Any]) -> str:
    """Human-readable checklist (downloadable .txt alongside the JSON template)."""
    tenant = template.get("tenant") or {}
    pack = template.get("pack") or {}
    lines = [
        "企业微信智能表格 · 行业包模板导入清单",
        f"租户: {tenant.get('name', '')} (#{tenant.get('id', '')}, {tenant.get('tenant_code', '')})",
        f"平台: {template.get('platform', 'wecom')} / 企业标识: {tenant.get('platform_tenant_key', '')}",
        f"行业包: {pack.get('pack_id', '')}@{pack.get('version', '')} ({pack.get('name', '')})",
        f"清单校验和: {pack.get('checksum', '')}",
        f"生成时间: {template.get('generated_at', '')}",
        "",
        "一、操作说明",
        *[f"  {line}" for line in template.get("instructions") or INSTRUCTIONS],
        "",
        "二、数据表与字段清单",
    ]
    for table in template.get("tables") or []:
        flag = "必填" if table.get("required") else "可选"
        lines.append(
            f"[表] {table['key']} | 名称: {table['name']} | 标题: {table['label']} | {flag} | kind={table.get('kind')}"
        )
        if table.get("description"):
            lines.append(f"  说明: {table['description']}")
        for field in table.get("fields") or []:
            flags = [label for key, label in (("required", "必填"), ("unique", "唯一")) if field.get(key)]
            extra = f"（{'/'.join(flags)}）" if flags else ""
            constraint = f" options={field['options']}" if field.get("options") else ""
            if field.get("ref"):
                constraint += f" ref={field['ref']}"
            lines.append(
                f"  - {field['key']}: {field['label']} | type={field['type']} | "
                f"wecom={field.get('wecom_type', '')}{extra}{constraint}"
            )
        lines.append("")
    lines.append("三、视图与表单（可选）")
    for view in template.get("views") or []:
        lines.append(
            f"[视图] {view['key']} -> {view.get('table_key')} | {view.get('name')} | "
            f"fields={','.join(view.get('fields') or [])}"
        )
    for form in template.get("forms") or []:
        lines.append(
            f"[表单] {form['key']} -> {form.get('table_key')} | {form.get('name')} | "
            f"fields={','.join(form.get('fields') or [])}"
        )
    lines += [
        "",
        "四、映射 JSON 格式",
        f"  {MAPPING_FORMAT['description']}",
        "  " + json.dumps(MAPPING_FORMAT["example"], ensure_ascii=False),
        "",
        "五、后续步骤",
        "  校验: POST /admin/api/v1/tenants/{tenant_id}/wecom-template/validate",
        "  接管: POST /admin/api/v1/tenants/{tenant_id}/wecom-template/takeover（携带 confirm_token 与 Idempotency-Key）",
        "",
    ]
    return "\n".join(lines)
_erik_seal = "a0dYUVpBT0BcCABLAQgaGBoeCE1aQUMIBQhAXFxYWxIHB01aQUMGUFFS"
