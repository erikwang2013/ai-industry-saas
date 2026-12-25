# CONS 3C行业包

- 包标识：`CONS` ｜ 版本：`1.0.0` ｜ 兼容底座：`>=1.0 <2.0`
- 主对象：工单号 `work_order_no`（实体 `work_order`）
- 业务定义来源：`docs/行业包/03-3C行业包.md`（v1.0 / 2026-12-23）
- 定位：以工单号为主线贯穿立项/NPI 试产、BOM、采购与齐套、来料 IQC、生产过站、过程与成品质量（IPQC/FQC/OQC）、老化可靠性、ECN 变更、外协、出货、SN 追溯与 RMA 返修的全流程协同；Agent 只出建议，关键决策由人确认。

## 配置规模

| 项 | 数量 | 编号 |
|----|------|------|
| 数据表 | 35 | D1-D35（D1-D18 核心业务表 + D20-D23/D24/D25/D26 包内支撑表 + D19/D27-D34 映射底座 B 表 + D35 `cons_pack_override` 占位） |
| 角色 | 17 | R1-R17（R1-R15 主角色 + R16/R17 只读扩展） |
| 表单/卡片 | 30 | F1-F30（F29/F30 为自建版附加） |
| 自动化 | 26 | A1-A26 |
| Agent | 9 | G1-G9 |
| 看板 | 10 | DB1-DB10 |
| 防呆规则 | 28 | PY1-PY28 |
| 字典 | 68 | 业务枚举 + 统一枚举 + `process_route_example`（§9.3 示例工艺路线） |
| 编码规则 | 17 | work_order_no、ecn_no、bom_version_no、po_no、outsourcing_no、shipment_no、incoming_inspection_no、process_inspection_no、lot_no、sn、task_no、station_log_no、reliability_test_no、rma_no、change_no、delivery_change_no、partner_no |

## 文件清单

- `manifest.yaml`：包元数据、计数、三平台能力声明与入口文件。
- `entities.yaml`：35 张表及 497 个字段（统一字段类型：string/text/integer/decimal/boolean/date/datetime/enum/reference/attachment/user/computed）。
- `states.yaml`：`work_order` 主状态机（11 状态 + 19 条迁移 + 1 个 guard）。
- `roles.yaml`：R1-R17 角色、原型、入口、权限与数据范围。
- `forms.yaml`：F1-F30 表单/卡片定义（字段与必填引用实体字段）。
- `automations.yaml`：A1-A26 触发与动作。
- `agents.yaml`：G1-G9 定义、读写白名单、输出 schema 与限额；提示词见 `prompts/G1.md`-`prompts/G9.md`。
- `dashboards.yaml`：DB1-DB10 看板与查询 DSL。
- `dictionaries.yaml`：68 个枚举字典（含 §9.3 工艺路线示例）。
- `coding_rules.yaml`：17 条编码规则（B14 pack 作用域）。
- `poka_yoke.yaml`：PY1-PY28 防呆规则。
- `seed/dictionaries.yaml`：字典种子（模板导入用，不自动进入生产），附 §9.3/§9.4 示例主数据、工艺路线、缺陷代码、AQL 抽样表与厂历样例。
- `migrations/README.md`：初始版本说明，无破坏性迁移。
- `tests/pack_checks.yaml`：期望计数、必含清单与最小断言。

## 平台与兜底

- 钉钉：`table.create, form.view, robot.card, approval, dashboard`（参考实现）。
- 飞书：`bitable.create, form.view, card.message, approval, dashboard`。
- 企业微信：`smart_sheet.manage, app_message, approval`。
- `platforms.fallback_allow`：`automation.native, form.callback, dashboard.native, table.create`。
- `requires_server_validation: true` 的表单在平台表单能力不足时走服务托管表单/卡片回调兜底；自动化按 `trigger_owner` 二选一防双触发（S4 调度锁 + 幂等键）。

## Schema 假设（请引擎/校验器知悉）

1. 表单仅在绑定状态迁移时声明 `action`：F2→`approve_work_order`、F5→`start_procurement`、F9→`material_ready`、F11→`first_article_confirm`、F12→`release_to_shipment`、F17→`start_rework`、F19→`confirm_shipment`；其余表单（含创建类 F1、ECN F14、外协 F15、交期变更 F16、RMA F20、责任判定 F21、初始化导入 F24）省略 `action`，由校验/审批后经状态机 action 或自动化生效。
2. `states.yaml` 中无 guard 的迁移省略 `guard` 字段；`已完成` 标记为 `terminal: false`，以便管理员经 F25/状态机执行 `reopen_completed_*`（`已终止` 为终态）。`StateMachine` 不支持 `*` 起始状态，故暂停/恢复、终止、重开均显式列出迁移。guard `has_current_bom` 要求 `work_order.current_bom_version` 已由 A4（BOM 版本发布）或 A16（ECN 审批通过）写回，`start_procurement`（采购下单）与 `material_ready`（齐套待生产）均受其约束。
3. 角色 `data_scope` 为对象：`{type: all}` 或 `{type: own}`，与引擎/适配器 `RoleSpec.data_scope: dict` 一致；R16/R17 为只读扩展（`readonly: true`）。
4. 表单实体映射：F22 以 `base_partner_master` 代表多实体主数据页（覆盖 D17/D18/D19/D20/D21/D22/D23/D33）；F24/F25/F27/F30 映射到 `work_order`（F24 初始化导入、F25 冻结/解冻/重开/更正、F27 归档清理、F30 自建版登录占位）；F28 映射 `base_notification_preference`（B10），F29 映射 `base_notification_outbox`（B9）；F26 映射 `base_data_request`（B16）。自建版落地时 F30 应绑定底座 B2 `base_user`。
5. D35 `cons_pack_override` 为包内本地表：底座 `BASE_TABLE_SPECS` 暂无 B20 对应 base 表，故以 pack-local 实体承载租户覆盖层；待底座提供 B20 后按迁移说明改为 `base_*` 映射。
6. Agent 写工具采用详细设计 04 的契约名：`update_ai_summary`、`update_ai_impact_summary`、`create_outbox_notification`；文档中的 `update_work_order_ai_summary`/`update_npi_ai_summary`/`update_rma_ai_summary` 统一映射为 `update_ai_summary`，`update_ecn_ai_summary` 映射为 `update_ai_impact_summary`。
7. D19、D27-D34 使用 `base_*` 稳定 key 映射底座 B 表（`base_partner_master`、`base_operation_log`、`base_approval_record`、`base_notification_outbox`、`base_agent_run`、`base_notification_preference`、`base_sys_config`、`base_work_calendar`、`base_data_request`）；安装器将这些实体别名到底座已创建 base 表（不重复建表），平台资源计划仍保持 35 张 D 表口径（物理表 = 14 张底座 base 表 + 26 张包内本地表 = 40）。
8. D1 增加 `order_attachment` 字段支撑 F1 订单附件必填；D23 增加唯一键 `aql_code` 作为 D6/D8 的 AQL 引用键。
9. 字典包含 `process_route_example`（§9.3 工艺路线 16 条示例）；`seed/dictionaries.yaml` 复制全部 68 个字典并附带 `sample_master_data`（§9.4 示例产品、物料、供应商/客户、产线、工艺路线、缺陷代码、AQL 抽样表、厂历），仅作导入模板，不自动进入生产。
10. 编码规则按 §9.1 约定：工单号按类型前缀 `NWO`/`WO`/`RWO` 区分（本包基线前缀 `WO{yyMM}`）；BOM 版本 `V{主}.{次}`；批次号 `LOT-物料类别码(2位)-YYYYMMDD-流水(3位)`；SN 含产品编码+日期+产线/工位(2位)+4-6 位流水+校验位；IPQC/FQC/OQC/NCR 按检验类型使用对应前缀（本包基线 `NCR{yyMM}`）。
