# TEXT 纺织行业包

- 包标识：`TEXT` ｜ 版本：`1.0.0` ｜ 兼容底座：`>=1.0 <2.0`
- 主对象：布号 `fabric_no`（实体 `fabric_master`）
- 业务定义来源：`docs/行业包/02-纺织行业包.md`（v1.0 / 2026-12-23）
- 定位：以布号为主线贯穿订单受理、工艺设计、打样确认、原料采购、排产、织造、坯布检验、外发/印染、成品检验、包装入库、出货对账与结案复盘的全流程协同；Agent 只出建议，关键决策与审批由人确认。

## 配置规模

| 项 | 数量 | 编号 |
|----|------|------|
| 数据表 | 31 | D1-D31（D1-D14 核心业务表 + D15-D22 包内支撑表 + D23-D31 映射底座 B 表） |
| 角色 | 16 | R1-R16（R1-R14 主角色 + R15/R16 只读扩展） |
| 表单/卡片 | 32 | F1-F32（F31/F32 为自建版附加） |
| 自动化 | 24 | A1-A24 |
| Agent | 8 | G1-G8 |
| 看板 | 9 | DB1-DB9 |
| 防呆规则 | 24 | PY1-PY24 |
| 字典 | 56 | fabric_status、color、unit、sample_type、confirm_result、purchase_category、arrival_status、inspection_result、outsourcing_process、color_check_result、fabric_processing_mode、processing_mode、weaving_process、dyeing_process、inspection_stage、inspection_type、grade_result、defect_type、test_item、test_result、sign_status、settlement_status、responsibility_type、responsible_party_type、responsibility_confirm_status、record_status、change_type、approval_status、review_status、recipe_approval_status、recipe_type、equipment_type、equipment_status、maintenance_status、process_type、lot_diff_grade、lot_status、delivery_change_biz_type、packing_mode、rework_source、rework_type、rework_unit、approval_action、notification_channel、outbox_status、read_status、agent_report_type、agent_run_status、feedback_type、partner_type、partner_category、sys_config_scope、sys_config_type、data_request_type、data_request_status、day_type |
| 编码规则 | 12 | fabric_no、order_no、purchase_no、outsourcing_no、change_no、delivery_change_no、dye_lot_no、roll_no、recipe_no、material_code、machine_no、partner_no |

## 文件清单

- `manifest.yaml`：包元数据、计数、三平台能力声明与入口文件。
- `entities.yaml`：31 张表及字段（统一字段类型：string/text/integer/decimal/boolean/date/datetime/enum/reference/attachment/user/computed）。
- `states.yaml`：`fabric_master` 主状态机（16 状态 + 30 条迁移 + 4 个 guard）。
- `roles.yaml`：R1-R16 角色、原型、入口、权限与数据范围。
- `forms.yaml`：F1-F32 表单/卡片定义（字段与必填引用实体字段）。
- `automations.yaml`：A1-A24 触发与动作（事件驱动 + 定时扫描）。
- `agents.yaml`：G1-G8 定义、读写白名单、输出 schema 与限额；提示词见 `prompts/G1.md`-`prompts/G8.md`。
- `dashboards.yaml`：DB1-DB9 看板与查询 DSL。
- `dictionaries.yaml`：56 个枚举字典。
- `coding_rules.yaml`：编码规则（B14 pack 作用域）。
- `poka_yoke.yaml`：PY1-PY24 防呆规则。
- `seed/dictionaries.yaml`：字典种子（模板导入用，不自动进入生产）。
- `migrations/README.md`：初始版本说明，无破坏性迁移。
- `tests/pack_checks.yaml`：期望计数、必备清单与最小断言。

## 平台与兜底

- 钉钉：`table.create, form.view, robot.card, approval, dashboard`（参考实现）。
- 飞书：`bitable.create, form.view, card.message, approval, dashboard`。
- 企业微信：`smart_sheet.manage, app_message, approval`。
- `platforms.fallback_allow`：`automation.native, form.callback, dashboard.native, table.create`。
- `requires_server_validation: true` 的表单在平台表单能力不足时走服务托管表单/卡片回调兜底；自动化按 `trigger_owner` 二选一防双触发。

## Schema 假设（请引擎/校验器知悉）

1. 表单仅在绑定状态迁移时声明 `action`：F1→`accept_order`、F2→`confirm_process`、F4→`sample_confirmed`、F7→`materials_kitted`、F9→`start_weaving`、F14→`inspection_passed`、F16→`rework_approved`、F17→`packing_inbound`、F18→`shipment_delivered`、F19→`settlement_confirmed`；其余表单（含创建类 F3/F6/F8/F10/F11/F12/F13/F15、多类型变更 F20、交期变更 F21、主数据/配置/导入/归档/数据请求/自建版 F22-F32）省略 `action`，由校验/审批后经状态机 action 或自动化生效。
2. `states.yaml` 中无 guard 的迁移省略 `guard` 字段（校验器不接受空字符串）；`已完成` 标记为 `terminal: false`，以便管理员经 F28 执行 `reopen_fabric`（`已终止` 为终态）；为避免引擎状态机不支持通配 `from: "*"`，暂停/终止/恢复按来源状态拆分为独立 action（`suspend_*`、`terminate_fabric`、`cancel_order`、`resume_fabric`、`reopen_fabric`），每个 action 唯一。
3. 角色 `data_scope` 为对象：`{type: all}` 或 `{type: own}`，与引擎/适配器 `RoleSpec.data_scope: dict` 一致。
4. F31 实体为 `base_notification_outbox`（D24）；F32 为自建版附加，当前映射到 `fabric_master` 占位字段，自建版落地时应绑定底座 B2 `base_user`（未包含在 D1-D31 中）。
5. 枚举值直接用中文；`fabric_master.processing_mode` 为 自产/外发/混合（字典 `fabric_processing_mode`），`dyeing_record.processing_mode` 为 内部/外发（字典 `processing_mode`），与状态机 guard `processing_mode_valid`（检查 `自产/外发/混合`）一致。
6. Agent 写工具采用引擎白名单契约名：`update_ai_summary`（写 D1 `fabric_master.ai_summary`）、`update_ai_impact_summary`（写 D14 `unplanned_change.ai_impact_summary`）、`create_outbox_notification`；对应详细设计中的行业语义工具名（如 update_fabric_ai_summary / update_change_ai_summary）。
7. D23-D31 使用 `base_*` 稳定 key 映射底座 B11/B9/B13/B17/B12/B14/B15/B16/B10；安装器会将这些实体别名到底座已创建的 base 表（不重复建表），并把清单字段补充到对应 base 表，平台资源计划仍保持 31 张 D 表口径（安装后适配器表总数 36 = 14 张底座表 + 22 张包内表）。
8. 免印染直转：`fabric_master.dye_free = true` 时，坯布检验合格经 `grey_inspection_dye_free`（guard `is_dye_free`）直接进入 `待成品检验`；非免印染经 `grey_inspection_passed`（guard `needs_dyeing`）进入 `印染中`。
9. 相对详细设计补充的字段（不改变表数量）：D1 增加 `sample_attachment`（F1 来样必传）、D3 增加 `confirm_attachment`（F4 客户确认依据）、D6 增加 `processing_mode`（加工方式确认入口）、D10 增加 `inbound_qty`/`warehouse_location`（坯布检验入库）、D14 增加 `rework_source`/`rework_type`/`rework_qty`/`rework_unit`（F16 返工/让步申请）、D21 增加 `confirmer`（动态授权确认人）、D24 增加 `order_no`（通知关联订单）。
10. D1 中无独立 `freeze_reason` 字段，冻结/解冻记录统一存 `freeze_note`；交付直连配置（平台直接下发到包）暂不在 1.0.0 覆盖，留待二期。
