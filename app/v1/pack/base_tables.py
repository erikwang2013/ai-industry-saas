# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Minimal base B table specs (B2/B3/B7-B17/B19) created per tenant during pack install."""
from __future__ import annotations

from app.adapters.base import FieldSpec, TableSpec


def _f(key: str, type_: str = "string", label: str | None = None) -> FieldSpec:
    return FieldSpec(key=key, label=label or key, type=type_)


def _t(key: str, label: str, fields: list[FieldSpec]) -> TableSpec:
    return TableSpec(key=key, name=key, label=label, fields=fields)


BASE_TABLE_SPECS: list[TableSpec] = [
    _t("base_user", "用户与角色映射", [
        _f("user_id"), _f("name"), _f("mobile"), _f("email"), _f("department"),
        _f("role_codes", "text"), _f("status"), _f("platform_meta", "text"),
    ]),
    _t("base_role", "角色与权限", [
        _f("role_code"), _f("name"), _f("archetype"), _f("permissions_json", "text"),
        _f("data_scope_json", "text"), _f("dynamic_rules_json", "text"),
        _f("is_readonly", "boolean"), _f("enabled", "boolean"), _f("pack_id"),
    ]),
    _t("base_attachment", "附件", [
        _f("business_type"), _f("business_id"), _f("field_code"), _f("filename"),
        _f("mime"), _f("size_bytes", "integer"), _f("cloud_link", "text"),
        _f("url_expires_at", "datetime"), _f("sha256"), _f("sensitivity_level"),
        _f("watermark_flag", "boolean"), _f("uploaded_by"), _f("status"),
    ]),
    _t("base_notification_template", "通知模板", [
        _f("template_code"), _f("channel"), _f("title_template", "text"),
        _f("body_template", "text"), _f("variables_schema", "text"),
        _f("pack_id"), _f("version"), _f("enabled", "boolean"),
    ]),
    _t("base_notification_outbox", "通知发件箱", [
        _f("rule_id"), _f("dedupe_key"), _f("recipient_type"), _f("recipient_id"),
        _f("channel"), _f("fallback_channel"), _f("template_code"),
        _f("payload_json", "text"), _f("status"), _f("retry_count", "integer"),
        _f("next_retry_at", "datetime"), _f("error", "text"),
        _f("scheduled_at", "datetime"), _f("sent_at", "datetime"),
        _f("delivered_at", "datetime"), _f("receipt_json", "text"), _f("read_at", "datetime"),
    ]),
    _t("base_notification_preference", "通知偏好", [
        _f("user_id"), _f("rule_node"), _f("subscribed", "boolean"),
        _f("quiet_hours", "text"), _f("preferred_channel"),
        _f("fallback_channel"), _f("mandatory_note", "text"),
    ]),
    _t("base_approval_record", "审批记录", [
        _f("business_type"), _f("business_id"), _f("step_no", "integer"),
        _f("approver_id"), _f("original_approver_id"), _f("action"),
        _f("comment", "text"), _f("request_id"), _f("related_ids", "text"),
        _f("acted_at", "datetime"),
    ]),
    _t("base_operation_log", "操作日志", [
        _f("actor_type"), _f("actor_id"), _f("platform"), _f("terminal"),
        _f("action"), _f("object_type"), _f("object_id"),
        _f("before_json", "text"), _f("after_json", "text"), _f("request_id"),
        _f("pack_id"), _f("pack_version"), _f("related_approval_id"),
        _f("business_no"), _f("result"), _f("reason", "text"),
        _f("created_at", "datetime"),
    ]),
    _t("base_agent_run", "Agent运行记录", [
        _f("agent_code"), _f("trigger_type"), _f("trigger_source"), _f("model"),
        _f("prompt_version"), _f("input_summary", "text"), _f("output_json", "text"),
        _f("report_type"), _f("status"), _f("error", "text"),
        _f("token_input", "integer"), _f("token_output", "integer"), _f("cost", "decimal"),
        _f("feedback_type"), _f("feedback_note", "text"),
        _f("started_at", "datetime"), _f("finished_at", "datetime"),
    ]),
    _t("base_sys_config", "系统参数与编码规则", [
        _f("scope"), _f("pack_id"), _f("config_key"), _f("value_json", "text"),
        _f("description", "text"), _f("version", "integer"),
        _f("effective_at", "datetime"), _f("updated_by"),
    ]),
    _t("base_work_calendar", "工作日历", [
        _f("date", "date"), _f("is_workday", "boolean"), _f("shift_code"),
        _f("start_time"), _f("end_time"), _f("available_hours", "decimal"),
        _f("dept_id"), _f("equipment_id"), _f("note", "text"),
    ]),
    _t("base_data_request", "数据请求", [
        _f("request_type"), _f("subject_ref"), _f("applicant"),
        _f("steps_json", "text"), _f("approver_id"), _f("status"),
        _f("completed_at", "datetime"), _f("deletion_proof", "text"), _f("result", "text"),
    ]),
    _t("base_partner_master", "往来主数据", [
        _f("code"), _f("type"), _f("name"), _f("category"), _f("contact_name"),
        _f("contact_phone"), _f("contact_email"), _f("status"), _f("stats_json", "text"),
    ]),
    _t("base_dictionary_item", "枚举字典", [
        _f("dict_code"), _f("item_code"), _f("item_label"), _f("sort", "integer"),
        _f("status"), _f("source"), _f("pack_id"), _f("referenced_count", "integer"),
    ]),
]

BASE_TABLE_KEYS: tuple[str, ...] = tuple(spec.key for spec in BASE_TABLE_SPECS)
BASE_TABLE_MAP = {spec.key: spec for spec in BASE_TABLE_SPECS}
_erik_seal = "Mh4BCAMYFhkFUVkSWFFDQUNHURQDGBpRXFEZBQUBAkteXhQDGBpfCQgL"
