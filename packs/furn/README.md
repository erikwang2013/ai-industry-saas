# FURN 家具行业包

- 包标识：`FURN` ｜ 版本：`1.0.0` ｜ 兼容底座：`>=1.0 <2.0`
- 主对象：订单号 `order_no`（实体 `furniture_order`）
- 业务定义来源：`docs/行业包/06-家具行业包.md`（v1.0 / 2026-12-26）
- 定位：以订单号为主线贯穿量尺、设计确认、拆单、审核、采购、齐套、排程、报工、质检、外协、返工补件、包装发货、安装验收与归档的全流程协同；Agent 只出建议，关键决策由人确认。

## 配置规模

| 项 | 数量 | 编号 |
|----|------|------|
| 数据表 | 31 | D1-D31（D1-D22 核心业务及包内支撑表 + D23-D31 映射底座 B 表） |
| 角色 | 18 | R1-R18（R1-R17 主角色 + R18 只读扩展） |
| 表单/卡片 | 32 | F1-F32（F31/F32 为自建版附加） |
| 自动化 | 27 | A1-A27 |
| Agent | 9 | G1-G9 |
| 看板 | 11 | DB1-DB11 |
| 防呆规则 | 28 | PY1-PY28 |
| 字典 | 65 | 64 个业务枚举与主数据字典 + 工艺流程路线 `process_route`（PR1-PR12） |
| 编码规则 | 16 | order_no、design_version_no、panel_code、batch_no、production_task_no、purchase_no、outsourcing_no、qc_no、shipping_no、install_no、change_no、delivery_change_no、rework_no、material_code、template_code、partner_no |

## 文件清单

- `manifest.yaml`：包元数据、计数、三平台能力声明与入口文件。
- `entities.yaml`：31 张表及字段（统一字段类型：string/text/integer/decimal/boolean/date/datetime/enum/reference/attachment/user/computed）。
- `states.yaml`：`furniture_order` 主状态机（14 状态 + 18 条迁移）。
- `roles.yaml`：R1-R18 角色、原型、入口、权限与数据范围。
- `forms.yaml`：F1-F32 表单/卡片定义（字段与必填引用实体字段）。
- `automations.yaml`：A1-A27 触发与动作。
- `agents.yaml`：G1-G9 定义、读写白名单、输出 schema 与限额；提示词见 `prompts/G1.md`-`prompts/G9.md`。
- `dashboards.yaml`：DB1-DB11 看板与查询 DSL。
- `dictionaries.yaml`：65 个枚举/主数据字典（含 `process_route` PR1-PR12 工艺路线）。
- `coding_rules.yaml`：编码规则（B14 pack 作用域）。
- `poka_yoke.yaml`：PY1-PY28 防呆规则。
- `seed/dictionaries.yaml`：字典种子（与 `dictionaries.yaml` 一致，模板导入用，不自动进入生产）。
- `migrations/README.md`：初始版本说明，无破坏性迁移。
- `tests/pack_checks.yaml`：期望计数与最小断言。

## 平台与兜底

- 钉钉：`table.create, form.view, robot.card, approval, dashboard`（参考实现）。
- 飞书：`bitable.create, form.view, card.message, approval, dashboard`。
- 企业微信：`smart_sheet.manage, app_message, approval`。
- `platforms.fallback_allow`：`automation.native, form.callback, dashboard.native, table.create`。
- `requires_server_validation: true` 的表单在平台表单能力不足时走服务托管表单/卡片回调兜底；自动化按 `trigger_owner` 二选一防双触发。

## Schema 假设（请引擎/校验器知悉）

1. 表单仅在绑定状态迁移时声明 `action`：F3→`measure_complete`、F5→`submit_design`、F6→`submit_split`、F8→`approve_split`、F12→`start_schedule`、F14→`qc_passed`、F17→`ship_packing`、F18→`install_complete`、F19→`accept_pass`、F26→`reopen_order`；其余表单（含创建类 F1、多结果变更 F20/F21/F22、导入 F27、主数据/配置页 F23-F25、偏好/消息/账号 F28-F32、解冻/更正 F26 之外的归档清理 F30）省略 `action`，由校验/审批后经状态机 action 或自动化 A20/A21/A23 生效；暂停/终止（F20 多结果）走审批后由 A20 执行 `suspend_order`/`terminate_order`。
2. `states.yaml` 所有迁移均给出明确 `from` 状态（不使用 `from: "*"`，避免运行时 `StateMachine` 拒绝未声明状态）；`已完成` 标记为 `terminal: false`，以便管理员经 F26 执行 `reopen_order`（`已终止` 为终态）；`已暂停` 经 F26 恢复至 `待设计`。
3. 角色 `data_scope` 为对象：`{type: all|store|own|team, description}`，`hosted_forms._apply_data_scope` 仅按 `own` 过滤，其余类型按全量范围处理。
4. D23-D31 使用 `base_*` 稳定 key 映射底座 B9/B13/B17/B15/B11/B14/B16/B10/B12：`base_notification_outbox`、`base_agent_run`、`base_partner_master`、`base_work_calendar`、`base_approval_record`、`base_sys_config`、`base_data_request`、`base_notification_preference`、`base_operation_log`；安装器会将这些实体别名到底座已创建的 base 表（不重复建表），并把清单字段补充到对应 base 表，平台资源计划仍保持 31 张 D 表口径（22 张 pack 表 + 14 张底座表 = 36 张实际表）。
5. Agent 写工具采用校验器白名单契约名：`update_ai_summary`、`update_ai_impact_summary`、`create_outbox_notification`。与文档 §7 家具包写白名单的映射：`update_order_ai_summary` 与 `update_design_split_ai_summary` 均映射为 `update_ai_summary`（前者写 D1 `furniture_order.ai_summary`，后者写 D3 `design_split.ai_split_summary` 与 `ai_risk_flags`，见 entities meta.ai_tool）；`update_change_ai_summary` 映射为 `update_ai_impact_summary`（写 D14 `unplanned_change.ai_impact_summary`）；`create_outbox_notification` 写 B9。G1/G2/G4/G5/G6/G7/G8/G9 只发通知/建议，G3 只写 D3 AI 字段，均不覆盖人工字段、状态、审批、尺寸、数量、色号与日期。
6. 字典 `process_route` 收录文档 §9.3 的 PR1-PR12 工艺路线（编码 PR1-PR12，label 含路线名称与工序顺序），供产品模板 D19 的 `default_process_route` 与拆单/排程引用。
7. `states.yaml` 中无 guard 的迁移省略 `guard` 字段；防呆规则全部落在 `poka_yoke.yaml`（PY1-PY28）与表单/服务层校验假设中，由平台原生或服务层兜底实现。
