# DSGN 设计行业包

- 包标识：`DSGN` ｜ 版本：`1.0.0` ｜ 兼容底座：`>=1.0 <2.0`
- 主对象：项目号 `project_no`（实体 `design_project`）
- 业务定义来源：`docs/行业包/07-设计行业包.md`（v1.0）
- 定位：以项目号为主线贯穿商机、合同回款、需求确认、设计任务与版本、评审与修改轮次、范围变更、外包、交付验收与源文件移交、复盘与售后的全流程协同；Agent 只出建议，关键决策由人确认。

## 配置规模

| 项 | 数量 | 编号 |
|----|------|------|
| 数据表 | 26 | D1-D26（D1-D15/D25/D26 包内实体 + D16-D24 映射底座 B 表） |
| 角色 | 14 | R1-R14（R1-R12 主角色 + R13/R14 只读扩展） |
| 表单/卡片 | 29 | F1-F29（F23-F29 为自建版附加） |
| 自动化 | 25 | A1-A25 |
| Agent | 9 | G1-G9 |
| 看板 | 10 | DB1-DB10 |
| 防呆规则 | 26 | PY1-PY26 |
| 字典 | 31 | project_status、project_type、lead_stage、demand_source、lost_reason、contract_status、milestone_type、milestone_status、design_task_type、task_priority、version_type、version_status、review_type、review_conclusion、opinion_category、opinion_close_status、revision_round_type、change_type、outsourcing_type、outsourcing_acceptance、delivery_type、source_handover_status、acceptance_status、after_sale_status、record_status、lead_record_status、quote_status、confirm_status、change_approval_status、deliverable_type、service_pricing_unit |
| 编码规则 | 11 | project_no、lead_no、contract_no、quote_no、outsourcing_no、change_no、after_sale_no、delivery_no、version_no、partner_no、service_code |

## 文件清单

- `manifest.yaml`：包元数据、计数、三平台能力声明与入口文件。
- `entities.yaml`：26 张表及字段（统一字段类型：string/text/integer/decimal/boolean/date/datetime/enum/reference/attachment/user/computed）。
- `states.yaml`：`design_project` 主状态机（13 状态 + 16 条迁移 + 5 个 guard）。
- `roles.yaml`：R1-R14 角色、原型、入口、权限与数据范围。
- `forms.yaml`：F1-F29 表单/卡片定义（字段与必填引用实体字段）。
- `automations.yaml`：A1-A25 触发与动作。
- `agents.yaml`：G1-G9 定义、读写白名单、输出 schema 与限额；提示词见 `prompts/G1.md`-`prompts/G9.md`。
- `dashboards.yaml`：DB1-DB10 看板与查询 DSL。
- `dictionaries.yaml`：31 个枚举字典。
- `coding_rules.yaml`：编码规则（B14 pack 作用域）。
- `poka_yoke.yaml`：PY1-PY26 防呆规则。
- `seed/dictionaries.yaml`：字典与种子主数据（标准阶段模板 14 项、服务项 14 项、交付物模板、客户/供应商样例、工作日历；模板导入用，不自动进入生产）。
- `migrations/README.md`：初始版本说明，无破坏性迁移。
- `tests/pack_checks.yaml`：期望计数与最小断言。

## 平台与兜底

- 钉钉：`table.create, form.view, robot.card, approval, dashboard`（参考实现）。
- 飞书：`bitable.create, form.view, card.message, approval, dashboard`。
- 企业微信：`smart_sheet.manage, app_message, approval`。
- `platforms.fallback_allow`：`automation.native, form.callback, dashboard.native, table.create`。
- `requires_server_validation: true` 的表单在平台表单能力不足时走服务托管表单/卡片回调兜底；自动化按 `trigger_owner` 二选一防双触发。

## Schema 假设（请引擎/校验器知悉）

1. 表单仅在绑定状态迁移时声明 `action`：F7→`confirm_requirement`、F10→`submit_design`、F14→`confirm_final`、F16→`submit_delivery`、F17→`customer_acceptance_passed`、F18→`final_payment_received`；其余表单（含创建类 F1、任务/评审/轮次/变更/外包/交付/售后/自建版管理表单）省略 `action`，由校验/审批后经状态机 action 或自动化生效。`design_version` 上的 `submit_design` 表单（F10）与 `design_project` 上的 `confirm_requirement`（F7）为跨实体表单，由服务层校验后推进主对象状态。
2. `states.yaml` 中无 guard 的迁移省略 `guard` 字段；`已完成` 标记为 `terminal: true`（完成后经复盘/售后闭环），`已终止` 标记为 `terminal: false`，以便 R1 经审批后执行 `reopen_project` 重开项目；状态机未使用 `from: "*"`（运行时仅支持显式 from/to），暂停/终止/恢复/重开均为显式迁移。
3. 角色 `data_scope` 为对象：除 `{type: all}` / `{type: own}` 外，R5 为 `{type: group}`（设计组），R10 客户代表为 `{type: external_token, ...}`（仅指定项目指定版本与确认页、链接默认 7 天、禁止下载源文件），R13 为 `{type: participated}`（仅本人参与记录），R14 为 `{type: all, amount_masked: true}` 只读；与引擎/适配器 `RoleSpec.data_scope: dict` 一致。
4. F23-F29 为自建版附加：F23/F24/F29 实体为 `base_data_request`/`design_project`（归档、清理、数据销毁），F25 实体 `base_partner_master`（并维护 D25 服务项与 D26 交付物模板），F26 `base_sys_config`，F27 `dsgn_notification_rule`，F28 `base_notification_preference`。
5. 枚举值除特别说明外直接使用中文标签；`project_no` 编码规则按项目类型选用前缀 `BR/GR/ID/SP/UI`，格式 `DS-{yyyy}-{type_code}-{seq}`；`version_no` 在项目内按 `V{major}.{minor}` 递增，定稿后不可复用。
6. Agent 写工具采用详细设计 04 的契约名：`update_ai_summary`、`update_ai_impact_summary`、`create_outbox_notification`；G5 报价建议只输出建议不写业务表（`write_tools: []`），G1 项目总控、G4 回款与合同、G8 复盘与毛利问答仅对 R1/R14 授权。
7. D16-D24 使用 `base_*` 稳定 key 映射底座 B12/B9/B13/B17/B11/B15/B14/B16/B10；安装器会将这些实体别名到底座已创建的 base 表（不重复建表），并把清单字段补充到对应 base 表。安装后平台表为 14 张底座表 + 17 张包内表 = 31 张（清单 D 表口径仍为 26）。
8. 标准阶段模板（14 项）与项目类型裁剪、服务项与交付物模板作为种子数据放在 `seed/dictionaries.yaml`；状态迁移的中文状态 key 与 `project_status` 字典、`states.yaml`、`design_project.status` 选项保持一致。
