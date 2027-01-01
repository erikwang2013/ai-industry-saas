# CRAFT 手工品行业包

- 包标识：`CRAFT` ｜ 版本：`1.0.0` ｜ 兼容底座：`>=1.0 <2.0`
- 主对象：订单号 `order_no`（实体 `craft_order`）
- 定位：手工艺品定制与生产全流程协同（需求确认、打样样品确认、材料采购、来料检验、手作生产、质检、返工、包装、出货与客诉）。

## 配置规模

| 项 | 数量 |
|----|------|
| 数据表 | 22（包内业务表 + 9 张映射底座 B 表的 base_* 表） |
| 角色 | 12 |
| 表单/卡片 | 26 |
| 自动化 | 20 |
| Agent | 6 |
| 看板 | 7 |
| 防呆规则 | 12 |
| 字典 | 22 |
| 编码规则 | 11 |

## 文件清单

- `manifest.yaml`：包元数据、计数、三平台能力声明与入口文件。
- `entities.yaml`：22 张表及字段（统一字段类型：string/text/integer/decimal/boolean/date/datetime/enum/reference/attachment/user/computed）。
- `states.yaml`：`craft_order` 主状态机。
- `roles.yaml`：12 个角色、原型、入口、权限与数据范围。
- `forms.yaml`：26 个表单/卡片定义。
- `automations.yaml`：20 条自动化触发与动作。
- `agents.yaml`：6 个 Agent 定义、读写白名单、输出 schema 与限额；提示词见 `prompts/`。
- `dashboards.yaml`：7 个看板与查询 DSL。
- `dictionaries.yaml`：22 个枚举字典。
- `coding_rules.yaml`：编码规则（B14 pack 作用域）。
- `poka_yoke.yaml`：12 条防呆规则。
- `seed/dictionaries.yaml`：字典种子（模板导入用，不自动进入生产）。
- `migrations/README.md`：初始版本说明，无破坏性迁移。
- `tests/pack_checks.yaml`：期望计数与最小断言。

## 平台与兜底

- 钉钉：`table.create, form.view, robot.card, approval, dashboard`。
- 飞书：`bitable.create, form.view, card.message, approval, dashboard`。
- 企业微信：`smart_sheet.manage, app_message, approval`。
- `platforms.fallback_allow`：`automation.native, form.callback, dashboard.native, table.create`。
- `requires_server_validation: true` 的表单在平台表单能力不足时走服务托管表单/卡片回调兜底。

## Schema 假设

1. 表单仅在绑定状态迁移时声明 `action`；其余表单省略 `action`，由校验/审批后经状态机 action 生效。
2. 角色 `data_scope` 为对象：`{type: all}` 或 `{type: own}`。
3. 写工具采用详细设计 04 的契约名：`update_ai_summary`、`update_ai_impact_summary`、`create_outbox_notification`。
4. base_* 实体别名到底座已创建的 base 表（不重复建表），安装器会把清单字段补充到对应 base 表。
