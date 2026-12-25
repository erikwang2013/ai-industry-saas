# CHGR 充电器行业包

- 包标识：`CHGR` ｜ 版本：`1.0.0` ｜ 兼容底座：`>=1.0 <2.0`
- 主对象：批次号 `batch_no`（实体 `charger_batch`，强关联订单号 `order_no` → `sales_order`，支持一单多批）
- 业务定义来源：`docs/行业包/04-充电器行业包.md`
- 定位：以批次号为主线贯穿客户订单、规格评审、BOM、采购、IQC、收货、生产工序、扫码投料、老化、安规、QC、返工、外协、包装出货、认证与客诉召回的全流程追溯；Agent 只出建议，关键判定与放行由人确认。

## 配置规模

| 项 | 数量 | 编号 |
|----|------|------|
| 数据表 | 32 | D1-D32（D1-D18 核心业务表 + D19/D24/D25/D31 包内表 + D20/D21/D22/D23/D26/D27/D28/D29/D30/D32 映射底座 B 表） |
| 角色 | 18 | R1-R18（R1-R16 主角色 + R17/R18 只读扩展） |
| 表单/卡片 | 32 | F1-F32（F31/F32 为自建版附加） |
| 自动化 | 27 | A1-A27 |
| Agent | 9 | G1-G9 |
| 看板 | 11 | DB1-DB11 |
| 防呆规则 | 26 | PY1-PY26 |
| 字典 | 32 | 第 9.2 节 29 个枚举/证书类型/通知字典 + 第 9.3 节 process_route（OP-01..OP-15）、process_route_example、production_resource_sample |
| 编码规则 | 19 | batch_no、order_no、spec_review_no、purchase_no、outsourcing_no、aging_no、safety_test_no、qc_no、shipment_no、rework_no、complaint_no、change_no、material_lot_no、iqc_no、production_task_no、picking_no、responsibility_no、partner_no、material_no |

## 文件清单

- `manifest.yaml`：包元数据、计数、三平台能力声明与入口文件。
- `entities.yaml`：32 张表及字段（统一字段类型：string/text/integer/decimal/boolean/date/datetime/enum/reference/attachment/user/computed）。
- `states.yaml`：`charger_batch` 主状态机（16 状态 + 29 条迁移 + 2 个 guard：`has_cert_scope`、`positive_plan_qty`）。
- `roles.yaml`：R1-R18 角色、原型、入口、权限与数据范围。
- `forms.yaml`：F1-F32 表单/卡片定义（字段与必填引用实体字段）。
- `automations.yaml`：A1-A27 触发与动作。
- `agents.yaml`：G1-G9 定义、读写白名单、输出 schema 与限额；提示词见 `prompts/G1.md`-`prompts/G9.md`。
- `dashboards.yaml`：DB1-DB11 看板与查询 DSL。
- `dictionaries.yaml`：32 个字典（§9.2 枚举 + §9.3 工艺路线/路线示例/产线设备样例）。
- `coding_rules.yaml`：19 条编码规则（B14 pack 作用域）。
- `poka_yoke.yaml`：PY1-PY26 防呆规则。
- `seed/dictionaries.yaml`：与 `dictionaries.yaml` 一致的字典种子（模板导入用，不自动进入生产）。
- `migrations/README.md`：初始版本说明，无破坏性迁移。
- `tests/pack_checks.yaml`：期望计数与最小断言。

## 平台与兜底

- 钉钉：`table.create, form.view, robot.card, approval, dashboard`（参考实现）。
- 飞书：`bitable.create, form.view, card.message, approval, dashboard`。
- 企业微信：`smart_sheet.manage, app_message, approval`。
- `platforms.fallback_allow`：`automation.native, form.callback, dashboard.native, table.create`。
- `requires_server_validation: true` 的表单在平台表单能力不足时走服务托管表单/卡片回调兜底；自动化按 `trigger_owner` 二选一防双触发。

## Schema 假设（请引擎/校验器知悉）

1. 表单仅在绑定状态迁移时声明 `action`：F2→`submit_spec_review`、F8→`release_batch`、F11→`start_aging`、F13→`submit_safety_test`、F19→`release_shipment`；其余表单（含创建类 F1/F3/F5/F6、记录类 F9/F10/F12/F14/F15、变更类 F17/F20/F21/F22、配置与归档类 F23-F30）省略 `action`，由校验/审批后经状态机 action 或自动化生效。
2. 状态机不使用 `*` 通配符（`StateMachine` 不展开通配）；所有迁移显式列出 from/to/action，action 全局唯一。无 guard 的迁移省略 `guard` 字段（校验器不接受空字符串）；`已终止` 为终态，`已完成` 可经 `reopen_batch`（F25/R16）重开。
3. `charger_batch.certification_standards`、`spec_review.fast_charge_protocol`/`safety_standard`、`rework_record.retest_items` 等多值字段在 `meta.multi` 标注，选项来自统一枚举；`certification_record.cert_no` 与 `cert_standard` 组合唯一在 `meta.unique_with` 声明。
4. 角色 `data_scope` 为对象：`{type: all}` 或 `{type: own}`，与引擎/适配器 `RoleSpec.data_scope: dict` 一致；R17/R18 `readonly: true` 不新增可写入口。
5. D19 `charger_notification_rule`、D24 `charger_process_dict`、D25 `production_resource`、D31 `responsibility_record` 为包内表；D20/D21/D22/D23/D26/D27/D28/D29/D30/D32 使用 `base_*` 稳定 key 映射底座 B12/B9/B13/B17/B15/B11/B14/B16/B10/B19，安装器将这些实体别名到底座已创建的 base 表（不重复建表）并把清单字段补充到对应 base 表；平台资源计划为 14 张底座表 + 22 张包内表 = 36 张。
6. Agent 写工具采用平台契约名：`update_ai_summary`（仅写 D1/D3/D18 的 AI 摘要字段）、`update_ai_impact_summary`（仅写 D15 `ai_impact_summary`）、`create_outbox_notification`（B9 通知）；详细设计中按对象命名的 `update_batch_ai_summary` 等映射到上述白名单工具。
7. F31 实体为 `base_notification_outbox`（D21）；F32 为自建版附加，当前映射到 `charger_batch` 占位字段，自建版落地时应绑定底座 `base_user`（未包含在 D1-D32 中）。
8. `production_resource` 仪器类资源的重量/容量、校准有效期与点检字段用于 A15 校准校验与 F14 点检表单；老化房容量并发按 PY10/PY13 由服务层乐观锁 + 调度锁兜底。
