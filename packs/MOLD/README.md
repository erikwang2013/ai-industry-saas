# MOLD 模具行业包

- 包标识：`MOLD` ｜ 版本：`1.0.0` ｜ 兼容底座：`>=1.0 <2.0`
- 主对象：模号 `mold_no`（实体 `mold_project`）
- 业务定义来源：`docs/行业包/01-模具行业包.md`（v2.0 / 2026-12-22）
- 定位：以模号为主线贯穿立项、设计、采购、收货、产能评估、编程、排程、上机、外发、变更与交付的全流程协同；Agent 只出建议，关键决策由人确认。

## 配置规模

| 项 | 数量 | 编号 |
|----|------|------|
| 数据表 | 25 | D1-D25（D1-D13 核心业务表 + D12/D17/D18/D20/D22 包内支撑表 + D13-D16/D19/D21/D23-D25 映射底座 B 表） |
| 角色 | 14 | R1-R14（R1-R12 主角色 + R13/R14 只读扩展） |
| 表单/卡片 | 26 | F1-F26（F25/F26 为自建版附加） |
| 自动化 | 22 | A1-A22 |
| Agent | 8 | G1-G8 |
| 看板 | 9 | DB1-DB9 |
| 防呆规则 | 24 | PY1-PY24 |
| 字典 | 12 | mold_type、project_status、production_type、change_type、design_task_type、purchase_category、arrival_status、inspection_result、responsibility_type、responsible_party_type、record_status、equipment_type |
| 编码规则 | 9 | mold_no、design_task_no、programming_task_no、purchase_no、outsourcing_no、change_no、delivery_no、delivery_change_no、partner_no |

## 文件清单

- `manifest.yaml`：包元数据、计数、三平台能力声明与入口文件。
- `entities.yaml`：25 张表及字段（统一字段类型：string/text/integer/decimal/boolean/date/datetime/enum/reference/attachment/user/computed）。
- `states.yaml`：`mold_project` 主状态机（8 状态 + 9 条迁移 + 2 个 guard）。
- `roles.yaml`：R1-R14 角色、原型、入口、权限与数据范围。
- `forms.yaml`：F1-F26 表单/卡片定义（字段与必填引用实体字段）。
- `automations.yaml`：A1-A22 触发与动作。
- `agents.yaml`：G1-G8 定义、读写白名单、输出 schema 与限额；提示词见 `prompts/G1.md`-`prompts/G8.md`。
- `dashboards.yaml`：DB1-DB9 看板与查询 DSL。
- `dictionaries.yaml`：12 个枚举字典。
- `coding_rules.yaml`：编码规则（B14 pack 作用域）。
- `poka_yoke.yaml`：PY1-PY24 防呆规则。
- `seed/dictionaries.yaml`：字典种子（模板导入用，不自动进入生产）。
- `migrations/README.md`：初始版本说明，无破坏性迁移。
- `tests/pack_checks.yaml`：期望计数与最小断言。

## 平台与兜底

- 钉钉：`table.create, form.view, robot.card, approval, dashboard`（参考实现）。
- 飞书：`bitable.create, form.view, card.message, approval, dashboard`。
- 企业微信：`smart_sheet.manage, app_message, approval`。
- `platforms.fallback_allow`：`automation.native, form.callback, dashboard.native, table.create`。
- `requires_server_validation: true` 的表单在平台表单能力不足时走服务托管表单/卡片回调兜底；自动化按 `trigger_owner` 二选一防双触发。

## Schema 假设（请引擎/校验器知悉）

1. 表单仅在绑定状态迁移时声明 `action`：F4→`purchase_split`、F6→`ready_for_capacity`、F7→`start_production`、F13→`delivery_confirm`、F14→`assembly_complete`；其余表单（含创建类 F1、多类型变更 F12、解冻/重开/更正 F18）省略 `action`，由校验/审批后经状态机 action 或自动化 A13 生效。
2. `states.yaml` 中无 guard 的迁移省略 `guard` 字段（校验器不接受空字符串）；`已完成` 标记为 `terminal: false`，以便管理员经 F18 执行 `reopen_project`（`已终止` 为终态）。
3. 角色 `data_scope` 为对象：`{type: all}` 或 `{type: own}`，与引擎/适配器 `RoleSpec.data_scope: dict` 一致。
4. F25 实体为 `base_notification_outbox`（D14）；F26 为自建版附加，当前映射到 `mold_project` 占位字段，自建版落地时应绑定底座 B2 `base_user`（未包含在 D1-D25 中）。
5. `production_type` 存储编码为 `internal` / `external`（对应中文标签“内部/外发”），与状态机 guard `is_internal_or_outsource` 一致；其余枚举值直接使用中文。
6. Agent 写工具采用详细设计 04 的契约名：`update_ai_summary`、`update_ai_impact_summary`、`create_outbox_notification`。
7. D13/D14/D15/D16/D19/D21/D23/D24/D25 使用 `base_*` 稳定 key 映射底座 B12/B9/B13/B17/B15/B11/B14/B16/B10；安装器会将这些实体别名到底座已创建的 base 表（不重复建表），并把清单字段补充到对应 base 表，平台资源计划仍保持 25 张 D 表口径。
