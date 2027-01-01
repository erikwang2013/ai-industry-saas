# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Dry-run validation for WeCom template resource mappings."""
from __future__ import annotations

import json
from typing import Any

from app.errors import AppError, ErrorCode
from app.v1.pack.installer import _sha
from app.v1.wecom_template_spec import as_text, norm_text
from app import i18n as _i18n


def parse_mapping(raw: Any) -> tuple[dict[str, Any], list[str]]:
    dupes: list[str] = []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise AppError(ErrorCode.VALIDATION_ERROR, "资源映射 JSON 不能为空", 422)

        def _hook(pairs):
            out = {}
            for key, value in pairs:
                if key in out:
                    dupes.append(str(key))
                out[key] = value
            return out

        try:
            data = json.loads(text, object_pairs_hook=_hook)
        except ValueError as exc:
            raise AppError(ErrorCode.VALIDATION_ERROR, _i18n.L('资源映射 JSON 解析失败: {0}', exc), 422) from exc
    elif isinstance(raw, dict):
        data = raw
    else:
        raise AppError(ErrorCode.VALIDATION_ERROR, "资源映射必须为 JSON 对象", 422)
    if not isinstance(data, dict):
        raise AppError(ErrorCode.VALIDATION_ERROR, "资源映射必须为 JSON 对象", 422)
    return data, dupes


def section_entries(
    section: Any, plural: str, singular: str, extra_keys: tuple[str, ...],
    blockers: list[dict[str, Any]], root_path: str,
) -> list[tuple[str, dict[str, Any], str]]:
    out: list[tuple[str, dict[str, Any], str]] = []
    seen: set[str] = set()
    if section is None:
        return out
    if isinstance(section, dict):
        items = list(section.items())
    elif isinstance(section, list):
        items = []
        for idx, item in enumerate(section):
            if not isinstance(item, dict):
                blockers.append({
                    "code": f"INVALID_{singular}", "path": f"{root_path}[{idx}]",
                    "message": f"{root_path}[{idx}] 必须为对象",
                })
                continue
            key = as_text(item.get("key")) or next(
                (as_text(item.get(k)) for k in extra_keys if as_text(item.get(k))), None
            )
            if not key:
                blockers.append({
                    "code": f"{singular}_KEY_MISSING", "path": f"{root_path}[{idx}]",
                    "message": f"{root_path}[{idx}] 缺少 key",
                })
                continue
            items.append((key, item))
    else:
        blockers.append({
            "code": f"INVALID_{plural.upper()}", "path": root_path,
            "message": f"{root_path} 必须为对象或数组",
        })
        return out
    for idx, (raw_key, raw_entry) in enumerate(items):
        key = as_text(raw_key)
        if not key:
            blockers.append({
                "code": f"{singular}_KEY_MISSING", "path": f"{root_path}[{idx}]",
                "message": f"{root_path} 存在空 key",
            })
            continue
        entry = raw_entry
        if isinstance(entry, str) and singular == "FIELD":
            entry = {"field_id": entry}
        if not isinstance(entry, dict):
            blockers.append({
                "code": f"INVALID_{singular}", "path": f"{root_path}.{key}",
                "message": f"{root_path}.{key} 必须为对象",
            })
            continue
        explicit = as_text(entry.get("key")) or next(
            (as_text(entry.get(k)) for k in extra_keys if as_text(entry.get(k))), None
        )
        if explicit and explicit != key:
            blockers.append({
                "code": f"{singular}_KEY_MISMATCH", "path": f"{root_path}.{key}",
                "message": f"{root_path}.{key} 的 key 与映射键 {explicit} 不一致",
                "expected": key, "actual": explicit,
            })
        if key in seen:
            blockers.append({
                "code": f"DUPLICATE_{singular}", "path": f"{root_path}.{key}",
                "message": f"重复的 {singular.lower()} key: {key}", "key": key,
            })
            continue
        seen.add(key)
        out.append((key, entry, f"{root_path}.{key}"))
    return out


def _check_field(
    tkey: str, fkey: str, fentry: dict[str, Any], fpath: str, tpl: dict[str, Any], tpl_field: dict[str, Any],
    blockers: list[dict[str, Any]], seen_field_ids: dict[str, str],
) -> dict[str, Any]:
    field_id = as_text(fentry.get("field_id")) or as_text(fentry.get("id"))
    if not field_id:
        blockers.append({
            "code": "FIELD_ID_MISSING", "path": fpath, "key": fkey,
            "message": f"字段 {tkey}.{fkey} 缺少 field_id",
        })
    elif field_id in seen_field_ids:
        blockers.append({
            "code": "DUPLICATE_FIELD_ID", "path": fpath, "key": fkey,
            "field_id": field_id, "first_field": seen_field_ids[field_id],
            "message": f"field_id {field_id} 被字段 {tkey}.{fkey} 与 {seen_field_ids[field_id]} 重复使用",
        })
    else:
        seen_field_ids[field_id] = f"{tkey}.{fkey}"
    norm_field: dict[str, Any] = {"field_id": field_id}
    label = as_text(fentry.get("label"))
    name = as_text(fentry.get("name"))
    ftype = as_text(fentry.get("type")) or as_text(fentry.get("field_type"))
    for actual in (label, name):
        if actual and norm_text(actual) != norm_text(tpl_field["label"]):
            blockers.append({
                "code": "FIELD_LABEL_MISMATCH", "path": fpath, "key": fkey,
                "expected": tpl_field["label"], "actual": actual,
                "message": f"字段 {tkey}.{fkey} 标题不匹配：期望 {tpl_field['label']}，实际 {actual}",
            })
            break
    if ftype and norm_text(ftype) != norm_text(tpl_field["type"]):
        blockers.append({
            "code": "FIELD_TYPE_MISMATCH", "path": fpath, "key": fkey,
            "expected": tpl_field["type"], "actual": ftype,
            "message": f"字段 {tkey}.{fkey} 类型不匹配：期望 {tpl_field['type']}，实际 {ftype}",
        })
    if label:
        norm_field["label"] = label
    if name:
        norm_field["name"] = name
    if ftype:
        norm_field["type"] = ftype
    return norm_field


def _optional_section(
    section_key: str, singular: str, template_map: dict[str, dict[str, Any]],
    id_field: str, mismatch_code: str, extra_keys: tuple[str, ...],
    data: dict[str, Any], blockers: list[dict[str, Any]], warnings: list[dict[str, Any]],
    normalized: dict[str, Any],
) -> int:
    provided = 0
    id_seen: dict[str, str] = {}
    entries = section_entries(
        data.get(section_key), section_key, singular, extra_keys, blockers, section_key,
    )
    for key, entry, path in entries:
        tpl = template_map.get(key)
        if tpl is None:
            warnings.append({
                "code": f"{singular}_EXTRA", "path": path, "key": key,
                "message": f"多余的映射项 {section_key}.{key}（模板中不存在，已忽略）",
            })
            continue
        item_id = as_text(entry.get(id_field)) or as_text(entry.get("id"))
        if not item_id:
            blockers.append({
                "code": f"{singular}_ID_MISSING", "path": path, "key": key,
                "message": f"{section_key}.{key} 缺少 {id_field}",
            })
        elif item_id in id_seen:
            blockers.append({
                "code": f"DUPLICATE_{singular}_ID", "path": path, "key": key,
                "message": f"{id_field} {item_id} 被 {section_key}.{key} 与 {id_seen[item_id]} 重复使用",
            })
        else:
            id_seen[item_id] = f"{section_key}.{key}"
        table_key = as_text(entry.get("table_key")) or as_text(entry.get("entity"))
        if table_key and table_key != tpl["table_key"]:
            blockers.append({
                "code": mismatch_code, "path": path, "key": key,
                "expected": tpl["table_key"], "actual": table_key,
                "message": f"{section_key}.{key} 关联表不匹配：期望 {tpl['table_key']}，实际 {table_key}",
            })
        norm: dict[str, Any] = {id_field: item_id, "table_key": table_key or tpl["table_key"]}
        for opt in ("name", "label"):
            val = as_text(entry.get(opt))
            if val:
                norm[opt] = val
        normalized[section_key][key] = norm
        provided += 1
    return provided


def evaluate_mapping(template: dict[str, Any], raw_mapping: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    data, json_dupes = parse_mapping(raw_mapping)
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for dup in dict.fromkeys(json_dupes):
        blockers.append({
            "code": "DUPLICATE_MAPPING_KEY", "path": "$", "key": dup,
            "message": f"映射 JSON 存在重复键: {dup}",
        })
    for root_key in data:
        if root_key not in ("tables", "views", "forms"):
            warnings.append({
                "code": "UNKNOWN_SECTION", "path": str(root_key),
                "message": f"未识别的映射段: {root_key}",
            })
    template_tables = {t["key"]: t for t in template["tables"]}
    template_views = {v["key"]: v for v in template["views"]}
    template_forms = {f["key"]: f for f in template["forms"]}
    normalized: dict[str, Any] = {"tables": {}, "views": {}, "forms": {}}
    seen_table_ids: dict[str, str] = {}
    seen_field_ids: dict[str, str] = {}
    req_tables_provided = opt_tables_provided = 0
    req_fields_provided = opt_fields_provided = 0
    table_entries = section_entries(
        data.get("tables"), "tables", "TABLE", ("table_key",), blockers, "tables",
    )
    for tkey, tentry, tpath in table_entries:
        tpl = template_tables.get(tkey)
        if tpl is None:
            warnings.append({
                "code": "TABLE_EXTRA", "path": tpath, "key": tkey,
                "message": f"多余的映射表 {tkey}（模板中不存在，已忽略）",
            })
            continue
        table_id = as_text(tentry.get("table_id")) or as_text(tentry.get("id"))
        if not table_id:
            blockers.append({
                "code": "TABLE_ID_MISSING", "path": tpath, "key": tkey,
                "message": f"表 {tkey} 缺少 table_id",
            })
        elif table_id in seen_table_ids:
            blockers.append({
                "code": "DUPLICATE_TABLE_ID", "path": tpath, "key": tkey,
                "table_id": table_id, "first_table": seen_table_ids[table_id],
                "message": f"table_id {table_id} 被表 {tkey} 与 {seen_table_ids[table_id]} 重复使用",
            })
        else:
            seen_table_ids[table_id] = tkey
        if tpl["required"]:
            req_tables_provided += 1
        else:
            opt_tables_provided += 1
        provided_name = as_text(tentry.get("name"))
        provided_label = as_text(tentry.get("label"))
        if (provided_name and norm_text(provided_name) != norm_text(tpl["name"])) or (
            provided_label and norm_text(provided_label) != norm_text(tpl["label"])
        ):
            warnings.append({
                "code": "TABLE_NAME_MISMATCH", "path": tpath, "key": tkey,
                "message": f"表 {tkey} 的 name/label 与模板不一致（以 table_id 为准）",
            })
        norm_table: dict[str, Any] = {"table_id": table_id, "fields": {}}
        if provided_name:
            norm_table["name"] = provided_name
        if provided_label:
            norm_table["label"] = provided_label
        tpl_fields = {f["key"]: f for f in tpl["fields"]}
        field_entries = section_entries(
            tentry.get("fields"), "fields", "FIELD", ("field_key",), blockers, f"{tpath}.fields",
        )
        for fkey, fentry, fpath in field_entries:
            tpl_field = tpl_fields.get(fkey)
            if tpl_field is None:
                warnings.append({
                    "code": "FIELD_EXTRA", "path": fpath, "key": fkey,
                    "message": f"表 {tkey} 中存在多余的字段映射 {fkey}（模板中不存在，已忽略）",
                })
                continue
            norm_table["fields"][fkey] = _check_field(
                tkey, fkey, fentry, fpath, tpl, tpl_field, blockers, seen_field_ids,
            )
            if tpl["required"]:
                req_fields_provided += 1
            else:
                opt_fields_provided += 1
        for tpl_field in tpl["fields"]:
            if tpl_field["key"] not in norm_table["fields"]:
                blockers.append({
                    "code": "FIELD_MISSING", "path": f"{tpath}.fields.{tpl_field['key']}",
                    "key": tpl_field["key"],
                    "message": f"表 {tkey} 缺少模板字段 {tpl_field['key']}（{tpl_field['label']}）",
                })
        normalized["tables"][tkey] = norm_table
    for tkey, tpl in template_tables.items():
        if tpl["required"] and tkey not in normalized["tables"]:
            blockers.append({
                "code": "TABLE_MISSING", "path": f"tables.{tkey}", "key": tkey,
                "message": f"缺少必填模板表 {tkey}（{tpl['name']}）",
            })
    views_provided = _optional_section(
        "views", "VIEW", template_views, "view_id", "VIEW_TABLE_MISMATCH",
        ("view_key",), data, blockers, warnings, normalized,
    )
    forms_provided = _optional_section(
        "forms", "FORM", template_forms, "form_id", "FORM_TABLE_MISMATCH",
        ("form_key",), data, blockers, warnings, normalized,
    )
    required_tables = [t for t in template["tables"] if t["required"]]
    optional_tables = [t for t in template["tables"] if not t["required"]]
    coverage = {
        "tables": {
            "required": len(required_tables), "provided": req_tables_provided,
            "optional": len(optional_tables), "optional_provided": opt_tables_provided,
        },
        "fields": {
            "required": sum(len(t["fields"]) for t in required_tables),
            "provided": req_fields_provided,
            "optional": sum(len(t["fields"]) for t in optional_tables),
            "optional_provided": opt_fields_provided,
        },
        "views": {"required": 0, "optional": len(template_views), "provided": views_provided},
        "forms": {"required": 0, "optional": len(template_forms), "provided": forms_provided},
    }
    pack = template["pack"]
    report = {
        "dry_run": True,
        "compatible": not blockers,
        "tenant": {
            "id": template["tenant"]["id"], "tenant_code": template["tenant"]["tenant_code"],
            "name": template["tenant"]["name"], "platform": template["tenant"]["platform"],
        },
        "pack": {
            "pack_id": pack["pack_id"], "version": pack["version"],
            "name": pack["name"], "checksum": pack["checksum"],
        },
        "blockers": blockers,
        "warnings": warnings,
        "coverage": coverage,
        "summary": {
            "tables": {"required": coverage["tables"]["required"], "provided": req_tables_provided},
            "fields": {"required": coverage["fields"]["required"], "provided": req_fields_provided},
            "views": {"optional": coverage["views"]["optional"], "provided": views_provided},
            "forms": {"optional": coverage["forms"]["optional"], "provided": forms_provided},
            "blockers": len(blockers), "warnings": len(warnings),
        },
        "mapping_hash": _sha(normalized),
    }
    return report, normalized
_erik_seal = "LAAfFh0GCAcbT0cMRk9dX11ZTwodBgRPQk8HGxsfHFVAQAodBgRBFxYV"
