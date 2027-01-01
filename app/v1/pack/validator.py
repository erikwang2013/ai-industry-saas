# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Validation rules for industry packs (manifest, cross-references, counts, capabilities)."""
from __future__ import annotations

import hashlib
import hmac
import re
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import PLATFORMS
from app.v1.pack.base_tables import BASE_TABLE_KEYS
from app.v1.pack.manifest import (
    COUNT_KEYS,
    evaluate_platform_capabilities,
    form_callback_level,
    get_capability_matrix,
    is_semver,
    load_pack_dir,
    version_satisfies,
)

UNIFIED_FIELD_TYPES = {
    "string", "text", "integer", "decimal", "boolean", "date", "datetime",
    "enum", "reference", "attachment", "user", "computed",
}
WRITE_TOOL_WHITELIST = {
    "update_ai_summary", "update_ai_impact_summary", "create_outbox_notification",
}
REQUIRED_ENTRYPOINTS = (
    "entities", "states", "roles", "forms", "automations", "agents", "dashboards",
)
PACK_ID_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,31}$")
GUARD_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _err(errors: list[dict], code: str, path: str, message: str) -> None:
    errors.append({"code": code, "path": path, "message": message})


def _as_list(doc: Any, key: str) -> Any:
    if isinstance(doc, dict):
        return doc.get(key)
    return doc


def _valid_cron(expr: str) -> bool:
    """Accept only standard 5-field cron expressions (minute hour dom month dow)."""
    parts = str(expr or "").strip().split()
    if len(parts) != 5:
        return False
    ranges = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    for field, (low, high) in zip(parts, ranges):
        for part in field.split(","):
            part = part.strip()
            if not part:
                return False
            step = 1
            if "/" in part:
                part, _, step_text = part.partition("/")
                if not step_text.isdigit() or int(step_text) <= 0:
                    return False
                step = int(step_text)
            if part in ("*", "?"):
                continue
            if "-" in part:
                start_text, _, end_text = part.partition("-")
                if not (start_text.isdigit() and end_text.isdigit()):
                    return False
                start, end = int(start_text), int(end_text)
            else:
                if not part.isdigit():
                    return False
                start = end = int(part)
            if start < low or end > high or start > end:
                return False
    return True


def _empty_result(errors: list[dict], warnings: list[dict] | None = None) -> dict[str, Any]:
    return {
        "valid": False,
        "errors": errors,
        "warnings": warnings or [],
        "manifest": None,
        "checksum": None,
        "counts": {},
        "resources": {},
        "capabilities": [],
        "blockers": [],
        "definitions": {},
        "platforms": [],
    }


def validate_pack_dir(
    pack_dir: str | Path,
    db: Session | None = None,
    platform: str | None = None,
    signature_key: str | None = None,
) -> dict[str, Any]:
    """Validate a pack directory. Never raises for validation findings."""
    try:
        loaded = load_pack_dir(pack_dir)
    except Exception as exc:  # noqa: BLE001 - load errors become validation errors
        return _empty_result([{"code": "PACK_LOAD_ERROR", "path": str(pack_dir), "message": str(exc)}])

    manifest = loaded.manifest
    files = loaded.files
    errors: list[dict] = []
    warnings: list[dict] = []
    blockers: list[dict] = []
    capabilities: list[dict] = []

    # --- manifest scalar fields -------------------------------------------
    for field_name in ("pack_id", "name", "version", "core_version"):
        if manifest.get(field_name) in (None, ""):
            _err(errors, "MANIFEST_MISSING_FIELD", field_name, f"manifest.{field_name} is required")

    pack_id = manifest.get("pack_id")
    if pack_id not in (None, ""):
        if not isinstance(pack_id, str) or not PACK_ID_RE.match(pack_id):
            _err(errors, "PACK_ID_INVALID", "pack_id",
                 "pack_id must be 2-32 chars uppercase letters/digits/underscore starting with a letter")

    name = manifest.get("name")
    if name not in (None, "") and (not isinstance(name, str) or not name.strip()):
        _err(errors, "MANIFEST_INVALID_FIELD", "name", "name must be a non-empty string")

    version = manifest.get("version")
    if version not in (None, "") and not is_semver(version):
        _err(errors, "VERSION_INVALID", "version", f"version {version!r} is not valid SemVer")

    core_version = manifest.get("core_version")
    if core_version not in (None, ""):
        if not isinstance(core_version, str):
            _err(errors, "CORE_VERSION_INVALID", "core_version", "core_version must be a string constraint")
        else:
            try:
                constraint_ok = version_satisfies(get_settings().core_version, core_version)
            except ValueError as exc:
                _err(errors, "CORE_VERSION_INVALID", "core_version", str(exc))
            else:
                if not constraint_ok:
                    _err(errors, "PACK_INCOMPATIBLE", "core_version",
                         f"pack requires core_version {core_version!r}, current core is {get_settings().core_version}")

    # --- main_object -------------------------------------------------------
    mo = manifest.get("main_object")
    if "main_object" not in manifest:
        _err(errors, "MANIFEST_MISSING_FIELD", "main_object", "manifest.main_object is required")
    elif not isinstance(mo, dict):
        _err(errors, "MANIFEST_INVALID_FIELD", "main_object", "main_object must be an object")
        mo = None
    else:
        for sub in ("key", "label", "entity"):
            if not isinstance(mo.get(sub), str) or not mo.get(sub, "").strip():
                _err(errors, "MANIFEST_MISSING_FIELD", f"main_object.{sub}", f"main_object.{sub} is required")

    # --- counts ------------------------------------------------------------
    counts_cfg = manifest.get("counts")
    if "counts" not in manifest:
        _err(errors, "MANIFEST_MISSING_FIELD", "counts", "manifest.counts is required")
        counts_cfg = None
    elif not isinstance(counts_cfg, dict):
        _err(errors, "MANIFEST_INVALID_FIELD", "counts", "counts must be an object")
        counts_cfg = None
    else:
        for key in COUNT_KEYS:
            if key not in counts_cfg:
                _err(errors, "MANIFEST_MISSING_FIELD", f"counts.{key}", f"counts.{key} is required")
            else:
                val = counts_cfg.get(key)
                if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                    _err(errors, "MANIFEST_INVALID_FIELD", f"counts.{key}", f"counts.{key} must be a non-negative integer")

    # --- platforms shape ---------------------------------------------------
    platforms_cfg = manifest.get("platforms")
    if "platforms" not in manifest:
        _err(errors, "MANIFEST_MISSING_FIELD", "platforms", "manifest.platforms is required")
        platforms_cfg = {}
    elif not isinstance(platforms_cfg, dict) or not platforms_cfg:
        _err(errors, "MANIFEST_INVALID_FIELD", "platforms", "platforms must be a non-empty object")
        platforms_cfg = platforms_cfg if isinstance(platforms_cfg, dict) else {}
    declared_platforms: list[str] = []
    for p, cfg in platforms_cfg.items():
        if p == "fallback_allow":
            if not isinstance(cfg, list) or any(not isinstance(x, str) for x in cfg):
                _err(errors, "MANIFEST_INVALID_FIELD", "platforms.fallback_allow",
                     "fallback_allow must be a list of capability names")
            continue
        if p not in PLATFORMS:
            _err(errors, "MANIFEST_INVALID_FIELD", f"platforms.{p}", f"unsupported platform {p!r}")
            continue
        declared_platforms.append(p)
        if not isinstance(cfg, dict):
            _err(errors, "MANIFEST_INVALID_FIELD", f"platforms.{p}", "platform config must be an object")
            continue
        req = cfg.get("capabilities_required")
        if not isinstance(req, list) or any(not isinstance(x, str) for x in req):
            _err(errors, "MANIFEST_MISSING_FIELD", f"platforms.{p}.capabilities_required",
                 "capabilities_required must be a list of capability names")

    # --- entrypoints -------------------------------------------------------
    entrypoints_cfg = manifest.get("entrypoints")
    if "entrypoints" not in manifest:
        _err(errors, "MANIFEST_MISSING_FIELD", "entrypoints", "manifest.entrypoints is required")
    elif not isinstance(entrypoints_cfg, dict) or not entrypoints_cfg:
        _err(errors, "MANIFEST_INVALID_FIELD", "entrypoints", "entrypoints must be a non-empty object")
    else:
        for ep in REQUIRED_ENTRYPOINTS:
            if ep not in entrypoints_cfg:
                _err(errors, "ENTRYPOINT_MISSING", f"entrypoints.{ep}", f"entrypoints.{ep} is required")

    # --- entities ----------------------------------------------------------
    entities_raw = _as_list(files.get("entities"), "entities")
    if files.get("entities") is not None and not isinstance(entities_raw, list):
        _err(errors, "MANIFEST_INVALID_FIELD", "entities.entities", "entities must be a list")
        entities_raw = []
    entities_raw = entities_raw or []
    entity_keys: set[str] = set()
    entity_fields: dict[str, set[str]] = {}
    field_defs: dict[str, dict[str, dict]] = {}
    pending_refs: list[tuple[str, str]] = []
    for i, ent in enumerate(entities_raw):
        epath = f"entities.entities[{i}]"
        if not isinstance(ent, dict):
            _err(errors, "MANIFEST_INVALID_FIELD", epath, "entity must be an object")
            continue
        ekey = ent.get("key")
        if not isinstance(ekey, str) or not ekey.strip():
            _err(errors, "MANIFEST_MISSING_FIELD", f"{epath}.key", "entity key is required")
            continue
        if ekey in entity_keys:
            _err(errors, "DUPLICATE_KEY", f"{epath}.key", f"duplicate entity key: {ekey}")
        entity_keys.add(ekey)
        if not isinstance(ent.get("label"), str) or not ent.get("label", "").strip():
            _err(errors, "MANIFEST_MISSING_FIELD", f"{epath}.label", f"entity {ekey} label is required")
        fields = ent.get("fields")
        if not isinstance(fields, list):
            _err(errors, "MANIFEST_INVALID_FIELD", f"{epath}.fields", f"entity {ekey} fields must be a list")
            fields = []
        fkeys: set[str] = set()
        fdefs: dict[str, dict] = {}
        for j, fld in enumerate(fields):
            fpath = f"{epath}.fields[{j}]"
            if not isinstance(fld, dict):
                _err(errors, "MANIFEST_INVALID_FIELD", fpath, "field must be an object")
                continue
            fk = fld.get("key")
            if not isinstance(fk, str) or not fk.strip():
                _err(errors, "MANIFEST_MISSING_FIELD", f"{fpath}.key", "field key is required")
                continue
            if fk in fkeys:
                _err(errors, "DUPLICATE_KEY", f"{fpath}.key", f"duplicate field key {ekey}.{fk}")
            fkeys.add(fk)
            fdefs[fk] = fld
            ftype = fld.get("type")
            if ftype not in UNIFIED_FIELD_TYPES:
                _err(errors, "INVALID_FIELD_TYPE", f"{fpath}.type",
                     f"unsupported field type {ftype!r} for {ekey}.{fk}")
            if ftype == "enum":
                options = fld.get("options")
                if not isinstance(options, list) or len(options) == 0:
                    _err(errors, "ENUM_OPTIONS_REQUIRED", f"{fpath}.options",
                         f"enum field {ekey}.{fk} requires a non-empty options list")
            if ftype == "reference":
                ref = fld.get("ref")
                if not isinstance(ref, str) or not ref.strip():
                    _err(errors, "INVALID_REFERENCE", f"{fpath}.ref",
                         f"reference field {ekey}.{fk} requires ref")
                else:
                    pending_refs.append((f"{fpath}.ref", ref))
        entity_fields[ekey] = fkeys
        field_defs[ekey] = fdefs

    for ref_path, ref in pending_refs:
        ent_part, _, field_part = ref.partition(".")
        if ent_part.startswith("base_"):
            continue
        if ent_part not in entity_keys:
            _err(errors, "INVALID_REFERENCE", ref_path, f"reference target entity {ent_part!r} not found")
        elif field_part and field_part not in entity_fields.get(ent_part, set()):
            _err(errors, "INVALID_REFERENCE", ref_path, f"reference target field {ref!r} not found")

    if isinstance(mo, dict) and all(isinstance(mo.get(k), str) and mo.get(k, "").strip() for k in ("key", "label", "entity")):
        mo_entity = mo["entity"]
        mo_key = mo["key"]
        if mo_entity not in entity_keys:
            _err(errors, "MAIN_OBJECT_INVALID", "main_object.entity",
                 f"main_object.entity {mo_entity!r} not found in entities")
        elif mo_key not in entity_fields.get(mo_entity, set()):
            _err(errors, "MAIN_OBJECT_INVALID", "main_object.key",
                 f"main_object.key {mo_key!r} not found in entity {mo_entity}")
        else:
            fdef = field_defs[mo_entity][mo_key]
            if not fdef.get("unique") or not fdef.get("required"):
                _err(errors, "MAIN_OBJECT_INVALID", "main_object.key",
                     f"main_object key field {mo_entity}.{mo_key} must be marked unique and required")

    # --- roles -------------------------------------------------------------
    roles_raw = _as_list(files.get("roles"), "roles")
    if files.get("roles") is not None and not isinstance(roles_raw, list):
        _err(errors, "MANIFEST_INVALID_FIELD", "roles.roles", "roles must be a list")
        roles_raw = []
    roles_raw = roles_raw or []
    role_keys: set[str] = set()
    for i, role in enumerate(roles_raw):
        rpath = f"roles.roles[{i}]"
        if not isinstance(role, dict):
            _err(errors, "MANIFEST_INVALID_FIELD", rpath, "role must be an object")
            continue
        rkey = role.get("key")
        if not isinstance(rkey, str) or not rkey.strip():
            _err(errors, "MANIFEST_MISSING_FIELD", f"{rpath}.key", "role key is required")
            continue
        if rkey in role_keys:
            _err(errors, "DUPLICATE_KEY", f"{rpath}.key", f"duplicate role key: {rkey}")
        role_keys.add(rkey)
        if role.get("permissions") is not None and not isinstance(role.get("permissions"), list):
            _err(errors, "MANIFEST_INVALID_FIELD", f"{rpath}.permissions", "permissions must be a list")
        if role.get("data_scope") is not None and not isinstance(role.get("data_scope"), dict):
            _err(errors, "MANIFEST_INVALID_FIELD", f"{rpath}.data_scope", "data_scope must be an object")

    # --- states ------------------------------------------------------------
    state_doc = files.get("states")
    state_keys: set[str] = set()
    action_set: set[str] = set()
    if state_doc is not None:
        if not isinstance(state_doc, dict):
            _err(errors, "STATE_INVALID", "states", "states file must be an object")
        else:
            s_entity = state_doc.get("entity")
            if not isinstance(s_entity, str) or not s_entity:
                _err(errors, "STATE_INVALID", "states.entity", "states.entity is required")
            elif s_entity not in entity_keys:
                _err(errors, "STATE_INVALID", "states.entity", f"state entity {s_entity!r} not found in entities")

            states_list = state_doc.get("states")
            if not isinstance(states_list, list) or not states_list:
                _err(errors, "STATE_INVALID", "states.states", "states must be a non-empty list")
                states_list = []
            for i, st in enumerate(states_list):
                spath = f"states.states[{i}]"
                if not isinstance(st, dict):
                    _err(errors, "STATE_INVALID", spath, "state must be an object")
                    continue
                skey = st.get("key")
                if not isinstance(skey, str) or not skey.strip():
                    _err(errors, "MANIFEST_MISSING_FIELD", f"{spath}.key", "state key is required")
                    continue
                if skey in state_keys:
                    _err(errors, "DUPLICATE_KEY", f"{spath}.key", f"duplicate state key: {skey}")
                state_keys.add(skey)
                if not isinstance(st.get("label"), str) or not st.get("label", "").strip():
                    _err(errors, "MANIFEST_MISSING_FIELD", f"{spath}.label", f"state {skey} label is required")
                if st.get("terminal") is not None and not isinstance(st.get("terminal"), bool):
                    _err(errors, "STATE_INVALID", f"{spath}.terminal", "terminal must be a boolean")

            initial = state_doc.get("initial_state")
            if initial not in state_keys:
                _err(errors, "INITIAL_STATE_INVALID", "states.initial_state",
                     f"initial_state {initial!r} is not a declared state")

            guards = state_doc.get("guards")
            guard_names: set[str] = set()
            if guards is not None and not isinstance(guards, dict):
                _err(errors, "GUARD_INVALID", "states.guards", "guards must be an object of name -> expression")
            elif isinstance(guards, dict):
                for gname, gexpr in guards.items():
                    if not isinstance(gname, str) or not gname or not isinstance(gexpr, str) or not gexpr.strip():
                        _err(errors, "GUARD_INVALID", f"states.guards.{gname}",
                             "guard must map a name to a non-empty expression string")
                    else:
                        guard_names.add(gname)

            transitions = state_doc.get("transitions")
            if not isinstance(transitions, list):
                _err(errors, "TRANSITION_INVALID", "states.transitions", "transitions must be a list")
                transitions = []
            for i, tr in enumerate(transitions):
                tpath = f"states.transitions[{i}]"
                if not isinstance(tr, dict):
                    _err(errors, "TRANSITION_INVALID", tpath, "transition must be an object")
                    continue
                src, dst, action = tr.get("from"), tr.get("to"), tr.get("action")
                if not isinstance(src, str) or not src or (src not in state_keys and src != "*"):
                    _err(errors, "TRANSITION_INVALID", f"{tpath}.from", f"transition from {src!r} is not a known state")
                if not isinstance(dst, str) or dst not in state_keys:
                    _err(errors, "TRANSITION_INVALID", f"{tpath}.to", f"transition to {dst!r} is not a known state")
                if not isinstance(action, str) or not action.strip():
                    _err(errors, "TRANSITION_INVALID", f"{tpath}.action", "transition action is required")
                elif action in action_set:
                    _err(errors, "DUPLICATE_TRANSITION_ACTION", f"{tpath}.action",
                         f"duplicate transition action: {action}")
                else:
                    action_set.add(action)
                guard = tr.get("guard")
                if guard is not None:
                    if not isinstance(guard, str) or not guard.strip():
                        _err(errors, "GUARD_INVALID", f"{tpath}.guard", "transition guard must be a non-empty string")
                    elif (GUARD_IDENT_RE.match(guard.strip()) and isinstance(guards, dict)
                          and guards and guard.strip() not in guard_names):
                        _err(errors, "GUARD_INVALID", f"{tpath}.guard",
                             f"guard {guard!r} is not defined in states.guards")
                troles = tr.get("roles")
                if troles is not None:
                    if not isinstance(troles, list):
                        _err(errors, "TRANSITION_INVALID", f"{tpath}.roles", "roles must be a list")
                    else:
                        for rk in troles:
                            if rk != "*" and rk not in role_keys:
                                _err(errors, "TRANSITION_INVALID", f"{tpath}.roles", f"unknown role {rk!r}")

    # --- forms -------------------------------------------------------------
    forms_raw = _as_list(files.get("forms"), "forms")
    if files.get("forms") is not None and not isinstance(forms_raw, list):
        _err(errors, "MANIFEST_INVALID_FIELD", "forms.forms", "forms must be a list")
        forms_raw = []
    forms_raw = forms_raw or []
    form_keys: set[str] = set()
    form_defs: list[dict] = []
    for i, form in enumerate(forms_raw):
        fpath = f"forms.forms[{i}]"
        if not isinstance(form, dict):
            _err(errors, "FORM_INVALID", fpath, "form must be an object")
            continue
        form_defs.append(form)
        fkey = form.get("key")
        if not isinstance(fkey, str) or not fkey.strip():
            _err(errors, "MANIFEST_MISSING_FIELD", f"{fpath}.key", "form key is required")
            continue
        if fkey in form_keys:
            _err(errors, "DUPLICATE_KEY", f"{fpath}.key", f"duplicate form key: {fkey}")
        form_keys.add(fkey)
        fentity = form.get("entity")
        if not isinstance(fentity, str) or fentity not in entity_keys:
            _err(errors, "FORM_INVALID", f"{fpath}.entity", f"form {fkey} entity {fentity!r} not found in entities")
        froles = form.get("roles")
        if froles is not None:
            if not isinstance(froles, list):
                _err(errors, "FORM_INVALID", f"{fpath}.roles", f"form {fkey} roles must be a list")
            else:
                for rk in froles:
                    if rk != "*" and rk not in role_keys:
                        _err(errors, "FORM_INVALID", f"{fpath}.roles", f"form {fkey} references unknown role {rk!r}")
        faction = form.get("action")
        if faction is not None:
            if not isinstance(faction, str) or faction not in action_set:
                _err(errors, "FORM_INVALID", f"{fpath}.action", f"form {fkey} action {faction!r} not found in state transitions")
        rsv = form.get("requires_server_validation")
        if rsv is not None and not isinstance(rsv, bool):
            _err(errors, "FORM_INVALID", f"{fpath}.requires_server_validation",
                 f"form {fkey} requires_server_validation must be a boolean")

    # --- automations -------------------------------------------------------
    autos_raw = _as_list(files.get("automations"), "automations")
    if files.get("automations") is not None and not isinstance(autos_raw, list):
        _err(errors, "MANIFEST_INVALID_FIELD", "automations.automations", "automations must be a list")
        autos_raw = []
    autos_raw = autos_raw or []
    auto_keys: set[str] = set()
    for i, auto in enumerate(autos_raw):
        apath = f"automations.automations[{i}]"
        if not isinstance(auto, dict):
            _err(errors, "MANIFEST_INVALID_FIELD", apath, "automation must be an object")
            continue
        akey = auto.get("key")
        if not isinstance(akey, str) or not akey.strip():
            _err(errors, "MANIFEST_MISSING_FIELD", f"{apath}.key", "automation key is required")
            continue
        if akey in auto_keys:
            _err(errors, "DUPLICATE_KEY", f"{apath}.key", f"duplicate automation key: {akey}")
        auto_keys.add(akey)
        trigger = auto.get("trigger")
        if isinstance(trigger, dict):
            for cron_field in ("cron", "schedule"):
                cron_expr = trigger.get(cron_field)
                if isinstance(cron_expr, str) and cron_expr.strip() and not _valid_cron(cron_expr):
                    _err(errors, "AUTOMATION_INVALID", f"{apath}.trigger.{cron_field}",
                         f"invalid cron expression: {cron_expr!r}")

    # --- agents ------------------------------------------------------------
    agents_raw = _as_list(files.get("agents"), "agents")
    if files.get("agents") is not None and not isinstance(agents_raw, list):
        _err(errors, "MANIFEST_INVALID_FIELD", "agents.agents", "agents must be a list")
        agents_raw = []
    agents_raw = agents_raw or []
    valid_read_targets = entity_keys | set(BASE_TABLE_KEYS)
    agent_keys: set[str] = set()
    for i, agent in enumerate(agents_raw):
        gpath = f"agents.agents[{i}]"
        if not isinstance(agent, dict):
            _err(errors, "AGENT_INVALID", gpath, "agent must be an object")
            continue
        gkey = agent.get("key")
        if not isinstance(gkey, str) or not gkey.strip():
            _err(errors, "MANIFEST_MISSING_FIELD", f"{gpath}.key", "agent key is required")
            continue
        if gkey in agent_keys:
            _err(errors, "DUPLICATE_KEY", f"{gpath}.key", f"duplicate agent key: {gkey}")
        agent_keys.add(gkey)
        read_entities = agent.get("read_entities")
        if read_entities is not None:
            if not isinstance(read_entities, list):
                _err(errors, "AGENT_INVALID", f"{gpath}.read_entities", f"agent {gkey} read_entities must be a list")
            else:
                for target in read_entities:
                    if not isinstance(target, str) or (target not in valid_read_targets and not target.startswith("base_")):
                        _err(errors, "AGENT_INVALID", f"{gpath}.read_entities",
                             f"agent {gkey} read target {target!r} not found in entities")
        write_tools = agent.get("write_tools")
        if write_tools is not None:
            if not isinstance(write_tools, list):
                _err(errors, "AGENT_INVALID", f"{gpath}.write_tools", f"agent {gkey} write_tools must be a list")
            else:
                for tool in write_tools:
                    if tool not in WRITE_TOOL_WHITELIST:
                        _err(errors, "WRITE_TOOL_FORBIDDEN", f"{gpath}.write_tools",
                             f"agent {gkey} write tool {tool!r} is not in the allowed whitelist")

    # --- dashboards --------------------------------------------------------
    dash_raw = _as_list(files.get("dashboards"), "dashboards")
    if files.get("dashboards") is not None and not isinstance(dash_raw, list):
        _err(errors, "MANIFEST_INVALID_FIELD", "dashboards.dashboards", "dashboards must be a list")
        dash_raw = []
    dash_raw = dash_raw or []
    dash_keys: set[str] = set()
    for i, dash in enumerate(dash_raw):
        dpath = f"dashboards.dashboards[{i}]"
        if not isinstance(dash, dict):
            _err(errors, "MANIFEST_INVALID_FIELD", dpath, "dashboard must be an object")
            continue
        dkey = dash.get("key")
        if not isinstance(dkey, str) or not dkey.strip():
            _err(errors, "MANIFEST_MISSING_FIELD", f"{dpath}.key", "dashboard key is required")
            continue
        if dkey in dash_keys:
            _err(errors, "DUPLICATE_KEY", f"{dpath}.key", f"duplicate dashboard key: {dkey}")
        dash_keys.add(dkey)

    # --- optional lists ----------------------------------------------------
    def _validate_optional_list(entry_name: str, list_key: str, key_field: str, check_entity: bool = False) -> None:
        doc = files.get(entry_name)
        if doc is None:
            return
        items = _as_list(doc, list_key)
        if not isinstance(items, list):
            _err(errors, "MANIFEST_INVALID_FIELD", f"{entry_name}.{list_key}", f"{list_key} must be a list")
            return
        seen: set[str] = set()
        for i, item in enumerate(items):
            ipath = f"{entry_name}.{list_key}[{i}]"
            if not isinstance(item, dict):
                _err(errors, "MANIFEST_INVALID_FIELD", ipath, "item must be an object")
                continue
            ikey = item.get(key_field)
            if not isinstance(ikey, str) or not ikey.strip():
                _err(errors, "MANIFEST_MISSING_FIELD", f"{ipath}.{key_field}", f"{key_field} is required")
                continue
            if ikey in seen:
                _err(errors, "DUPLICATE_KEY", f"{ipath}.{key_field}", f"duplicate {key_field}: {ikey}")
            seen.add(ikey)
            if check_entity and item.get("entity") is not None:
                ent_ref = item.get("entity")
                if not isinstance(ent_ref, str) or (ent_ref not in entity_keys and not ent_ref.startswith("base_")):
                    _err(errors, "INVALID_REFERENCE", f"{ipath}.entity", f"unknown entity {ent_ref!r}")
            if entry_name == "dictionaries" and item.get("items") is not None:
                sub = item.get("items")
                if not isinstance(sub, list):
                    _err(errors, "MANIFEST_INVALID_FIELD", f"{ipath}.items", "dictionary items must be a list")
                    continue
                seen_items: set[str] = set()
                for j, subitem in enumerate(sub):
                    if not isinstance(subitem, dict) or not isinstance(subitem.get("code"), str) or not subitem.get("code"):
                        _err(errors, "MANIFEST_MISSING_FIELD", f"{ipath}.items[{j}].code", "dictionary item code is required")
                        continue
                    if subitem["code"] in seen_items:
                        _err(errors, "DUPLICATE_KEY", f"{ipath}.items[{j}].code",
                             f"duplicate dictionary item code {subitem['code']}")
                    seen_items.add(subitem["code"])

    _validate_optional_list("dictionaries", "dictionaries", "code")
    _validate_optional_list("coding_rules", "coding_rules", "key", check_entity=True)
    _validate_optional_list("poka_yoke", "poka_yoke", "key", check_entity=True)

    # --- counts consistency ------------------------------------------------
    actual = loaded.counts
    if isinstance(counts_cfg, dict):
        for key in COUNT_KEYS:
            dv = counts_cfg.get(key)
            if isinstance(dv, int) and not isinstance(dv, bool):
                av = actual.get(key, 0)
                if dv != av:
                    _err(errors, "COUNT_MISMATCH", f"counts.{key}",
                         f"manifest counts.{key}={dv} but actual={av}")

    checks_path = loaded.path / "tests" / "pack_checks.yaml"
    if checks_path.is_file():
        try:
            check_doc = yaml.safe_load(checks_path.read_text(encoding="utf-8")) or {}
        except Exception as exc:  # noqa: BLE001
            _err(errors, "PACK_CHECKS_INVALID", "tests/pack_checks.yaml", f"failed to parse pack checks: {exc}")
            check_doc = None
        if check_doc is not None and not isinstance(check_doc, dict):
            _err(errors, "PACK_CHECKS_INVALID", "tests/pack_checks.yaml", "pack checks must be an object")
        elif isinstance(check_doc, dict) and check_doc.get("expected_counts") is not None:
            expected = check_doc["expected_counts"]
            if not isinstance(expected, dict):
                _err(errors, "PACK_CHECKS_INVALID", "tests/pack_checks.yaml:expected_counts",
                     "expected_counts must be an object")
            else:
                combined = {**loaded.resources}
                for k, v in expected.items():
                    if k not in combined:
                        _err(errors, "CHECK_COUNT_MISMATCH",
                             f"tests/pack_checks.yaml:expected_counts.{k}", f"unknown expected count key {k}")
                    elif not isinstance(v, int) or isinstance(v, bool) or combined[k] != v:
                        _err(errors, "CHECK_COUNT_MISMATCH",
                             f"tests/pack_checks.yaml:expected_counts.{k}",
                             f"expected {k}={v} but actual={combined[k]}")

    # --- platform capabilities --------------------------------------------
    if platform is not None:
        if platform not in PLATFORMS:
            _err(errors, "MANIFEST_INVALID_FIELD", "platform", f"unsupported platform {platform!r}")
            check_platforms: list[str] = []
        elif platform not in declared_platforms:
            _err(errors, "PACK_INCOMPATIBLE", f"platforms.{platform}", f"pack does not support platform {platform}")
            check_platforms = []
        else:
            check_platforms = [platform]
    else:
        check_platforms = declared_platforms

    fallback_allow = platforms_cfg.get("fallback_allow")
    fallback_set = set(fallback_allow) if isinstance(fallback_allow, list) else set()
    for p in check_platforms:
        if not isinstance(platforms_cfg.get(p), dict):
            continue
        matrix = get_capability_matrix(p, db)
        entries, blk, warns = evaluate_platform_capabilities(manifest, p, matrix)
        capabilities.extend(entries)
        blockers.extend(blk)
        warnings.extend(warns)
        callback_native = form_callback_level(matrix) in ("native", "workaround")
        for form in form_defs:
            if form.get("requires_server_validation") and not callback_native and "form.callback" not in fallback_set:
                warnings.append({
                    "code": "FORM_SERVER_VALIDATION_HOSTED",
                    "path": f"forms.{form.get('key')}",
                    "message": (f"form {form.get('key')} requires server validation; form.callback is not "
                                f"native/workaround on {p}, service-hosted form fallback will be used"),
                })

    # --- optional HMAC signature ------------------------------------------
    settings = get_settings()
    sig = manifest.get("signature")
    key = signature_key if signature_key is not None else settings.pack_signature_key
    if sig not in (None, ""):
        if not isinstance(sig, str):
            _err(errors, "PACK_SIGNATURE_INVALID", "signature", "signature must be a string")
        elif key:
            expected_sig = hmac.new(str(key).encode("utf-8"), loaded.checksum.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected_sig):
                _err(errors, "PACK_SIGNATURE_INVALID", "signature",
                     "manifest signature does not match computed checksum")
        elif settings.pack_signature_required:
            _err(errors, "PACK_SIGNATURE_INVALID", "signature",
                 "manifest signature present but no pack_signature_key configured")
        else:
            warnings.append({"code": "PACK_SIGNATURE_UNVERIFIED", "path": "signature",
                             "message": "manifest signature present but no pack_signature_key configured; not verified"})
    elif settings.pack_signature_required:
        _err(errors, "PACK_SIGNATURE_REQUIRED", "signature",
             "pack_signature_required is enabled but manifest has no signature")

    return {
        "valid": len(errors) == 0 and len(blockers) == 0,
        "errors": errors,
        "warnings": warnings,
        "manifest": manifest,
        "checksum": loaded.checksum,
        "counts": loaded.counts,
        "resources": loaded.resources,
        "capabilities": capabilities,
        "blockers": blockers,
        "definitions": files,
        "platforms": declared_platforms,
    }
_erik_seal = "cV1CS0BbVVpGEhpRGxIAAgAEEldAW1kSHxJaRkZCQQgdHVdAW1kcSktI"
