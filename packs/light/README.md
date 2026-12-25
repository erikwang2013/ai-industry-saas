# LIGHT 照明灯具行业包

- 包标识：`LIGHT` ｜ 版本：`1.0.0` ｜ 兼容底座：`>=1.0 <2.0`
- 主对象：订单号 `order_no`（实体 `lighting_order`）
- 业务定义来源：`docs/行业包/05-照明灯具行业包.md`（v1.0.0 / 2026-12-26）
- 定位：以订单号为主线贯穿客户订单、设计选型、BOM 锁版、采购拆单、收货/IQC、生产工单与工序报工、老化/光电测试、外协、计划外变更/返工、包装出货与工程安装验收的全流程协同；Agent 只出建议，关键决策由人确认。

## 配置规模

| 项 | 数量 | 编号 |
|----|------|------|
| 数据表 | 29 | D1-D29（20 张包内表 D1-D15/D20-D24 + 9 张映射底座 B 表 D16-D19/D25-D29） |
| 角色 | 17 | R1-R17（R1-R15 主角色 + R16/R17 只读扩展） |
| 表单/卡片 | 30 | F1-F30（F28/F29 为自建版附加，F30 为设备校准管理） |
| 自动化 | 26 | A1-A26 |
| Agent | 9 | G1-G9 |
| 看板 | 10 | DB1-DB10 |
| 防呆规则 | 28 | PY1-PY28 |
| 字典 | 21 | order_status、order_type、fixture_category、material_category、purchase_category、arrival_status、outsourcing_type、design_task_type、change_type、inspection_result、nonconforming_handling、photometric_judgment、cct_bin、brightness_bin、voltage_bin、responsibility_type、responsible_party_type、record_status、equipment_type、partner_category、process_route |
| 编码规则 | 14 | order_no、design_task_no、work_order_no、purchase_no、outsource_no、shipment_no、installation_no、change_no、rework_no、delivery_change_no、product_model、material_code、receipt_batch、partner_no |

## 文件清单

- `manifest.yaml`：包元数据、计数、三平台能力声明与入口文件。
- `entities.yaml`：29 张表及字段（统一字段类型：string/text/integer/decimal/boolean/date/datetime/enum/reference/attachment/user/computed）。
- `states.yaml`：`lighting_order` 主状态机（12 状态 + 22 条迁移 + 1 个 guard）。
- `roles.yaml`：R1-R17 角色、原型、入口、权限与数据范围。
- `forms.yaml`：F1-F30 表单/卡片定义（字段与必填引用实体字段）。
- `automations.yaml`：A1-A26 触发与动作。
- `agents.yaml`：G1-G9 定义、读写白名单、输出 schema 与限额；提示词见 `prompts/G1.md`-`prompts/G9.md`。
- `dashboards.yaml`：DB1-DB10 看板与查询 DSL。
- `dictionaries.yaml`：21 个枚举/工序字典。
- `coding_rules.yaml`：编码规则（B14 pack 作用域）。
- `poka_yoke.yaml`：PY1-PY28 防呆规则。
- `seed/dictionaries.yaml`：字典种子（模板导入用，不自动进入生产）。
- `migrations/README.md`：初始版本说明，无破坏性迁移。
- `tests/pack_checks.yaml`：期望计数与最小断言。

## 平台与兜底

- 钉钉：`table.create, form.view, robot.card, approval, dashboard`（参考实现）。
- 飞书：`bitable.create, form.view, card.message, approval, dashboard`。
- 企业微信：`smart_sheet.manage, app_message, approval`。
- `platforms.fallback_allow`：`automation.native, form.callback, dashboard.native, table.create`。
- `requires_server_validation: true` 的表单在平台表单能力不足时走服务托管表单/卡片回调兜底；自动化按 `trigger_owner` 二选一防双触发；看板在 dashboard.native 不可用时走服务侧只读看板兜底。

## Schema 假设（请引擎/校验器知悉）

1. 表单仅在绑定状态迁移时声明 `action`：F4→`lock_bom`、F9→`issue_work_order`、F12→`photometric_pass`、F15→`ship_order`、F16→`acceptance_pass`；其余表单（含创建类 F1、变更 F14、返工任务 F17、解冻/重开/更正 F21）省略 `action`，由校验/审批后经状态机 action 或自动化 A13/A14/A15/A17/A23 生效。
2. `states.yaml` 无 guard 的迁移省略 `guard` 字段；`已完成` 标记 `terminal: false` 以便管理员经 F21 重开（`reopen_order`），`已终止` 为终态；因运行期状态机不支持 `from: "*"`，暂停/终止/恢复迁移显式枚举来源状态（`采购中`/`生产中`/`已暂停`），返工路径也使用显式迁移（`rework_from_production` 等）。
3. 角色 `data_scope` 为对象 `{type: all}` 或 `{type: own}`；R16/R17 为 `readonly: true`，R17 仅本人关联工程项目且不可见成本/供应商价格（PY20 服务层裁剪）。
4. F28 实体为 `base_notification_outbox`（D17）；F29 个人中心映射到 `lighting_order` 占位字段，自建版落地时应绑定底座 B2 `base_user`（不在 D1-D29 中，故未列入实体清单）。
5. D16-D19/D25-D29 使用 `base_*` 稳定 key 映射底座 B12/B9/B13/B17/B14/B11/B15/B10/B16（依次 D16/D17/D18/D19/D25/D26/D27/D28/D29）；安装器将这些实体别名到底座已创建的 base 表（不重复建表），并把清单字段补充到对应 base 表。按安装口径仍为 29 张 D 表；平台资源实际为 14 张底座 B 表 + 20 张包内表 = 34 张表。
6. Agent 写工具统一采用详细设计 04 的校验器白名单：`update_ai_summary`、`update_ai_impact_summary`、`create_outbox_notification`。文档 §7 中 `update_order_ai_summary`、`update_change_ai_summary`、`update_test_ai_summary` 分别映射为 `update_ai_summary`（D1 `ai_summary` / D10 `ai_quality_summary`）与 `update_ai_impact_summary`（D14 `ai_impact_summary`）；`create_outbox_notification` 写 B9。G1 问答 `qa_roles: [R1, R2]` 为只读，写回仅限 AI 摘要字段与通知。
7. 业务编码字段按 §9.1 补齐：D4 `purchase_no`、D11 `outsource_no`、D12 `shipment_no`、D13 `installation_no`、D14 `change_no`/`rework_no`、D6 `receipt_batch`；D1 增加 `attachment` 支持 F1 订单附件；D5 `batch_no` 表示物料批次号/卷盘号；D23 增加 `order_no` 关联订单以支撑主对象追溯与 A21。因总数固定 29 表且文档未设独立返工表，F17 返工任务落在 D14（`change_type=返工`），D14 增加 `rework_no/rework_qty/rework_process/recheck_requirement/recheck_result` 字段承载返工数量、返工工序、复检要求与复检结果。
8. 订单类型枚举采用 §9.2 的 `标准品配置/定制工程/工程项目（含安装）`；PY27 与 A14/A15 的工程类分支以 `工程项目（含安装）` 为准（文档正文简称“工程项目”）。
9. 字典将 §9.2“灯珠 BIN 档位”拆为 `cct_bin`/`brightness_bin`/`voltage_bin` 三个字典供 D3/D5 字段引用；另补充 D4/D19/D24 所需 `purchase_category`、`arrival_status`、`responsible_party_type`、`partner_category`，并把 §9.3 12 道工序路线作为 `process_route` 字典项（与 D20 种子配合）；合计 21 个字典。
10. 编码规则前缀延续 B14 元数据约定（`{yyyy}`/`{yyyyMMdd}`），并按文档示例扩展 `{yyMM}`（订单号 `SO{yyMM}-` → `SO2612-0001`）与 `{yyMMdd}`（收货批次 `IQC-{yyMMdd}-` → `IQC-YYMMDD-xxx`）；`product_model` 为 BOM 锁版时按 `{series}-{power}W-{cct}K-{beam}-V{version}` 生成（示例 `PL-24W-4000K-60D-V1`），`material_code` 用类别码（LB/DR/HS/LN/CP/RC/PC/HD/WR/PK/GL/SC/SM）+ 4 位流水。
11. F19 主数据维护页锚定 `base_partner_master`（供应商/客户）；D20 工序、D21 物料、D22 设备主数据维护由 F19/F30 与服务侧配置页承载（对照文档 F19 合并 B17/D20/D21/D22 的描述）。
12. `has_bom_locked` guard 校验订单主表 `bom_version` 非空，对应 F4 BOM 锁版后状态迁移 `设计中→采购中`（A4）；LIGHT 的初始状态为 `设计中`，所有表单/自动化拒绝绕过状态机直接改状态（PY10）。
13. 关键阈值与业务参数沿用文档 §13：老化 ≥4h（可配 2-24h）、光电阈值 J6、抽检 GB/T 2828.1 AQL 0.65、校准到期前 30 天提醒、审批超 24h 提醒/48h 升级、通知每日 08:30 汇总；字典与参数默认值写入 D25 `base_sys_config` 由底座 B14 管理。
