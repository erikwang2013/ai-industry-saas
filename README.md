[中文](README.md) | [English](README_EN.md)

# 通用协同管理 AI Agent 工作流 — 通用底座 + 行业包（多平台版）

> 钉钉 / 企业微信 / 飞书 三平台同构；后台选行业，自动套用该行业的表结构、流程、角色、表单、自动化、Agent 与看板
>
> 项目站点：<https://package.erik.xyz/ai-industry-saas/>（中英双语 · 项目宠物 · 搜索 · 图片放大）

## 简介

本项目是一套面向多行业的**通用协同管理方案与可运行服务实现（v2.12.0）**，包含总体方案、可开发级详细功能设计，以及 FastAPI 服务实现、14 个行业包定义、国内外主流大模型适配与钉钉 / 飞书 / 企业微信适配器，采用「**通用底座 + 行业包**」架构：

- **通用底座**：租户与组织、角色权限、审计、通知、审批、Agent 工具网关与运行时、行业包引擎、通用数据表 B1-B20、管理后台 Console，以及**后台选行业初始化**与**受控行业切换/升级**机制。
- **行业包**：声明式定义该行业的主对象、数据表、状态机流程、角色、表单、自动化、Agent、看板、字典/编码与防呆规则。租户在后台初始化时选择一次行业，系统预览校验后自动套用；后续切换行业或升级行业包走受控流程（冻结→快照/归档→安装→校验→激活→审计）。
- **控制面与数据面**：控制面（租户、行业包注册/绑定/操作记录、任务幂等、租户覆盖层、平台资源映射、平台凭据等）存放在服务侧运行态库（PostgreSQL 16，单机/开发可用 SQLite）；数据面业务数据沉淀在平台 AI 表格（通用 B 表 + 行业包 D 表）。
- **平台原则**：以"平台 AI 表格即业务系统"为原则（钉钉 AI 表格/多维表格、企业微信智能表格、飞书多维表格），不建设传统业务软件后台，不单独建设核心业务数据库；服务层承担 AI Agent 工具网关、行业包引擎、控制面运行态与管理后台 Console；平台缺失或受限能力由服务层定时扫描、API 写回及服务托管表单/只读看板/问答页/消息中心兜底。
- **操作入口**：基层员工通过平台卡片/表单/扫码/拍照操作（平台能力不足时使用服务托管 H5/Web 表单）；管理层通过视图/仪表盘/看板与 AI 问答掌控全局；AI Agent 在后台巡检、提醒、总结、问答与给出建议。
- **人工兜底**：AI 只做识别/建议/提醒/摘要；各行业包人工确认事项（如变更审批、生产/外协决策、项目关闭、责任判定等）必须由人确认；Agent 不绕过权限与审批，所有写回记录"来源：AI Agent"并进入操作日志。

## 架构

```
管理后台 Console（租户 / 选行业向导 / 行业包与升级切换 / 覆盖层 / 审计 / 健康检查 / 能力矩阵）
        │ HTTPS
通用底座（平台无关，单一来源）
  ├─ B1-B20 通用表（租户/用户/角色/行业包注册与绑定/附件/通知/审批/审计/Agent运行/系统参数编码/厂历/数据请求/往来主数据/枚举字典/覆盖层等）
  ├─ 元模型：主对象 / 数据表字段 / 状态机 / 角色权限 / 表单动作 / 自动化 / Agent / 看板问答 / 字典编码防呆
  ├─ 行业包引擎 IP1-IP12 + 后台选行业 INIT1-INIT9 + 受控切换/升级 SW1-SW10
  └─ 工具网关 S1-S10 / 通知与审批框架 / 看板与 AI 问答框架 / 技术保障 T1-T18 / 安全合规 SEC1-SEC19
        │ 加载行业包（manifest / 版本 / 校验和 / 签名）
行业包（可插拔，首批 14 个）
  ├─ 01 纺织 TEXT    ├─ 02 3C CONS      ├─ 03 充电器 CHGR
  ├─ 04 照明灯具 LIGHT  ├─ 05 家具 FURN   ├─ 06 设计 DSGN
  ├─ 07 五金加工制造 HW  ├─ 08 元器件 COMP  ├─ 09 手工品 CRAFT  ├─ 10 玩具制造 TOY
  ├─ 11 包装 PKG      ├─ 12 医疗器械 MED  ├─ 13 服装 GARM     └─ 14 模具 MOLD
  └─ 每包：表字段字典 D 系列 / 状态机 / 角色 R 系列 / 表单 F 系列 / 自动化 A 系列 / Agent G 系列 / 看板 DB 系列 / 防呆 PY 系列
        │ 同一接口契约 S9
平台适配层
  ├─ 表格适配器 / 视图表单适配器 / 消息适配器 / 审批适配器 / 身份适配器 / 自动化适配器 / 看板适配器 / 行业包安装适配器
        │
   钉钉   │   企业微信   │   飞书
        │ 数据面：平台 AI 表格（通用 B 表 + 行业包 D 表）
   控制面：服务运行态库（PostgreSQL 16 / 单机 SQLite；B1/B4/B5/B6/B18/B20 等）
```

**技术栈**：Python 3.12 单体服务（FastAPI + httpx + pydantic v2 + SQLAlchemy/Alembic + APScheduler/系统 cron），管理后台 Console 用 Jinja2 + HTMX 由服务托管；业务数据（数据面）沉淀在平台 AI 表格，服务侧仅保留控制面运行态库（PostgreSQL 16，单机/开发可用 SQLite；控制面物理表统一使用 `erik_` 前缀，如 `erik_tenants`、`erik_pack_snapshot`、`erik_llm_config`，由 Alembic 0004 迁移重命名）；按"通用底座 / 行业包定义 / 平台适配器（钉钉、企业微信、飞书）/ LLM / 调度"拆分模块，后续可按模块替换为 Go/Rust。

**实施原则**：先底座后行业包；统一底座与行业包定义单一来源；声明式行业包（不绕过安全与审计）；平台原生优先、缺失兜底；参数可配置；全程留痕；安全左移；租户单一行业绑定（初始化选一次，切换受控）。

### 架构设计图（SVG）

![架构设计](assets/diagrams/architecture.svg)

## 首批行业包

| 编号 | 行业包 | 包标识 | 主对象（主线键） | 文档 |
|------|--------|--------|------------------|------|
| 01 | 纺织 | TEXT | 布号/订单号（fabric_no/order_no） | [`docs/行业包/02-纺织行业包.md`](docs/行业包/02-纺织行业包.md) |
| 02 | 3C | CONS | 工单号（work_order_no） | [`docs/行业包/03-3C行业包.md`](docs/行业包/03-3C行业包.md) |
| 03 | 充电器 | CHGR | 批次号（batch_no）/订单号 | [`docs/行业包/04-充电器行业包.md`](docs/行业包/04-充电器行业包.md) |
| 04 | 照明灯具 | LIGHT | 订单号（order_no）/产品型号 | [`docs/行业包/05-照明灯具行业包.md`](docs/行业包/05-照明灯具行业包.md) |
| 05 | 家具 | FURN | 订单号（order_no） | [`docs/行业包/06-家具行业包.md`](docs/行业包/06-家具行业包.md) |
| 06 | 设计 | DSGN | 项目号（project_no） | [`docs/行业包/07-设计行业包.md`](docs/行业包/07-设计行业包.md) |
| 08 | 五金加工制造 | HW | 加工单号（job_no） | [`docs/行业包/08-五金加工制造行业包.md`](docs/行业包/08-五金加工制造行业包.md) |
| 09 | 元器件 | COMP | 订单号（order_no） | [`docs/行业包/09-元器件行业包.md`](docs/行业包/09-元器件行业包.md) |
| 10 | 手工品 | CRAFT | 订单号（order_no） | [`docs/行业包/10-手工品行业包.md`](docs/行业包/10-手工品行业包.md) |
| 11 | 玩具制造 | TOY | 订单号（order_no） | [`docs/行业包/11-玩具制造行业包.md`](docs/行业包/11-玩具制造行业包.md) |
| 12 | 包装 | PKG | 订单号（order_no） | [`docs/行业包/12-包装行业包.md`](docs/行业包/12-包装行业包.md) |
| 13 | 医疗器械 | MED | 订单号（order_no） | [`docs/行业包/13-医疗器械行业包.md`](docs/行业包/13-医疗器械行业包.md) |
| 14 | 服装 | GARM | 订单号（order_no） | [`docs/行业包/14-服装行业包.md`](docs/行业包/14-服装行业包.md) |
| 07 | 模具 | MOLD | 模号（mold_no） | [`docs/行业包/01-模具行业包.md`](docs/行业包/01-模具行业包.md) |

每个行业包均按同一详略模板给出：行业定位、端到端流程与状态机、数据表字典（D 系列，通用支撑映射 B 表）、角色与入口（R 系列）、表单与卡片（F 系列）、自动化触发（A 系列）、AI Agents（G 系列）、看板与 AI 问答（DB 系列）、编码规则/字典/样例数据、防呆规则（PY 系列）、初始化套用与验收清单、行业默认参数与决策、专属二期扩展、仓库落地差异。

14 个行业包定义已全部落地在 `packs/{text,cons,chgr,light,furn,dsgn,hw,comp,craft,toy,pkg,med,garm,mold}/`（manifest + 定义 YAML + prompts + seed + tests），均通过校验器、MemoryAdapter 能力档与真实包 E2E（飞书能力档、MOLD→TEXT 切换/回滚、DSGN 升级/回滚、三适配器内存网关安装与漂移）测试。

## 核心功能

### 功能设计图（SVG）

![功能设计](assets/diagrams/functional-design.svg)

### 通用底座

| 模块 | 能力 |
|------|------|
| 租户与行业包 | 租户开通、行业包注册/版本/签名、兼容性校验、安装预览、事务安装与回滚、租户单一行业绑定、覆盖层（非破坏性定制） |
| 后台选行业初始化 | 选择行业包→安装预览（表/角色/表单/自动化/Agent/看板/字典）→参数配置→确认审批→事务安装→初始导入→自检→激活；失败回滚不留半安装状态 |
| 受控切换与升级 | 同包升版（预览→快照→迁移→校验→回滚）；跨包切换（申请→影响报告→审批→冻结→快照/导出→归档旧包只读→安装新包→数据映射→校验→激活→审计→留存期满清理） |
| 通用表与元模型 | B1-B20：租户、用户组织、角色权限、行业包注册/绑定/操作记录、附件、通知模板/发件箱/偏好、审批记录、操作日志、Agent 运行、系统参数与编码规则、工作日历、数据请求与销毁、往来主数据、任务运行与幂等、枚举字典、租户覆盖层 |
| 通知与审批 | 模板化通知、发件箱重试/回执、升级/催办、静默与汇总、降级通道、个人偏好；SMTP 邮件（STARTTLS/SSL）与 HTTP 短信真实通道；审批路由、转交/撤回/超时提醒、平台审批适配 |
| 审计与安全 | 操作日志仅追加（含租户/行业包版本/平台标识/变更前后值/请求 ID/敏感操作）；Agent 安全、LLM 数据最小化与脱敏、租户隔离、附件与图纸保护、间接提示词注入防护、留存与销毁、供应链与行业包签名 |
| 接口安全与限流 | 入站按 IP 固定窗口限流与登录独立分桶（429 + Retry-After）；AES-256-GCM 请求/响应载荷加密中间件（可选强制）；回调验签 + 时间戳/nonce 防重放与飞书/企业微信原生 AES 回调解密；平台出站令牌桶；快照落盘可选 AES-GCM 加密；Console/Admin API CSRF Origin/Referer 同源校验与统一安全响应头（生产 HSTS）；未配置的 `vault:/kms:/secret:` 密钥引用 fail-closed |
| 大模型多供应商与配置 | 内置 22 个国内外主流 LLM 供应商预设；Console `/console/llm` 与 `/admin/api/v1/llm-config` 配置接口地址、模型与密钥（`env:` 引用或 AES-256-GCM 加密存储）；运行时优先使用控制台配置，其次环境变量/应用设置，最后供应商默认值 |
| Agent 运行时 | 统一工具网关 S1-S10、结构化输出 schema 校验、写回白名单、人工确认闸门、运行记录与人工反馈、LLM 评测门禁 |
| 看板与 AI 问答 | 看板框架与只读兜底页（缓存单飞防击穿、负缓存防穿透、TTL 抖动防雪崩，可选 Redis）、管理层 AI 问答（回答附主对象与记录依据） |
| 业务关停开关 | 9 项运行期开关（`FEATURE_*_ENABLED`）：表单与附件、看板、AI 问答/Agent、平台回调、初始导入、合规备份恢复、行业包生命周期写操作、企业微信模板向导、通知外发；关闭后 HTTP 返回 503 `FEATURE_DISABLED`，`/healthz` 暴露状态；通知外发暂停但发件箱保留待补发 |
| 生产调度、保留期清理与真实巡检 | 后台调度 Worker 按租户执行通知外发、自动化扫描、审批超时与漂移巡检（租户级异常隔离，`JobRunState` 全局原子锁防多实例重复，状态见 `/healthz` 与 `/metrics`）；**持久调度任务队列**（`erik_scheduler_task`，Alembic 0005）支持去重入队、租户并发限制、租约心跳、超时隔离、指数退避重试、死信 `dead + alert_flag`、历史查询与手工重跑（CLI/API）；自动清理过期会话/审计日志/无告警终态任务与终态调度任务（活动时间判断、分批删除且条件重检、异常隔离），备份/预留期维护循环多实例锁；钉钉/飞书/企业微信 HTTP 网关实现 `inspect_assets` 巡检——核心分节失败报 `ADAPTER_INSPECTION_FAILED`，可选分节失败写入 `errors` 并报 `ADAPTER_INSPECTION_PARTIAL` 且不误报缺失，records 按需拉取（对账仅拉 outbox） |
| 管理后台 Console | 概览、租户与选行业向导、初始导入、行业包管理、升级/切换控制台、租户覆盖层、审计查询、平台凭据、任务/告警重试、租户 Agent 运行记录、看板与问答洞察、健康检查/漂移、归档清理、企业微信模板导入向导、账号自助 `/console/account` 与用户管理 `/console/users`、**告警/任务中心 `/console/tasks`（筛选/分页、单条/批量重试、审计）、系统诊断 `/console/diagnostics`、计费与用量 `/console/billing`、基础中英 i18n 与移动端适配、MFA 账号安全 `/console/account`（TOTP/恢复码）、客户成功 `/console/customer-success`、帮助中心 `/console/help` 与 `auditor` 只读角色** |
| 运行时开关与运营闭环 | 9 项业务开关支持数据库运行时覆盖（Alembic 0006 `erik_runtime_feature_switch`）+ API `/admin/api/v1/feature-switches` + Console `/console/switches` + 审计，无需重启生效（2s 缓存 TTL）；通知渠道健康、失败 outbox 单条/批量重放 API 与 Console；自动化规则列表/启停并影响 `scan_due`/`handle_event` |
| 备份恢复与 LLM 成本治理 | `db backups` 备份目录查询与 `db restore --input --target-url --confirm-restore [--allow-overwrite]`（SQLite 原子恢复/PostgreSQL `pg_restore` + `PGPASSWORD`、覆盖保护）；LLM token/成本/月度指标与 `LLM_MONTHLY_TOKEN_BUDGET`/`LLM_MONTHLY_COST_BUDGET_USD` 预算保护（`LLM_BUDGET_EXCEEDED`）及 Grafana 面板 |
| 计费订阅与配额 | Alembic 0007 `erik_billing_plan`/`erik_tenant_subscription`/`erik_usage_event`；默认套餐（trial/starter/pro/enterprise）、套餐/租户订阅管理、幂等用量计量与月度聚合、`QUOTA_EXCEEDED` 429 配额检查（无订阅租户按 trial 套餐限额执行、配额预留按租户行加锁串行，SQLite 以写锁串行）、JSON/CSV 账单导出（SHA-256）与审计、Console `/console/billing` |
| 多租户安全与受控运维 | Alembic 0008 `erik_impersonation_grant`/`erik_hosted_token_revocation`/`erik_hosted_form_nonce`；平台管理员受控 impersonation（TTL ≤3600s、原因必填、禁止模拟平台管理员、撤销/停止立即生效、全程审计）；托管表单 token `jti` 撤销与 nonce 重放防护；跨租户拒绝 `tenant.access_denied` 审计与 IDOR 回归矩阵 |
| 平台适配韧性 | 按平台/租户令牌桶与全局窗口配额（配置 `REDIS_URL` 时租户桶与全局窗口经 Redis 跨实例共享，Redis 故障自动回退进程内；`PLATFORM_RATE_LIMITED` 429 + Retry-After、`PLATFORM_QUOTA_OVERRIDES` JSON 覆盖）；跨实例共享熔断状态（Redis/内存回退）；`JobRunState` 增量巡检/对账游标；分页/页数上限 `PLATFORM_PAGE_LIMIT_REACHED`；records 保持按需拉取 |
| PostgreSQL 16 集成与连接池 | `DB_POOL_SIZE`/`DB_MAX_OVERFLOW`/`DB_POOL_TIMEOUT`/`DB_POOL_RECYCLE`/`DB_POOL_PRE_PING`；真实 PostgreSQL 16 集成验证 Alembic 升降级、并发锁/租约互斥、JSON/时区、retention SQL 与 QueuePool 连接复用/上限 |
| 可观测性与合规 | 结构化 JSON 日志（`request_id`/`trace_id`/请求耗时）、W3C `traceparent` 与 `X-Trace-ID`；Prometheus `/metrics` 覆盖 build info、进程启动、任务/告警、快照、审计、调度时间、LLM token/成本/预算、适配器耗时/错误/限流/熔断、通知送达/重放/积压、备份结果、调度队列/死信/延迟与错误计数等指标；结构化错误日志脱敏；`deploy/monitoring/alerts.yml` 告警规则与 29 面板 Grafana（含 SLO/错误预算/burn-rate）；**审计导出** `/admin/api/v1/audit-logs/export`（JSON/CSV、PII 脱敏、SHA-256、导出审计）、审计哈希链校验与外部归档、`/admin/api/v1/compliance/report` 合规摘要；安全响应头/CSRF/熔断、受控 impersonation、托管 token 撤销、TOTP MFA、`auditor` 只读角色与生产配置 fail-fast |
| 企业登录与审计员只读 | Alembic 0009 为 `erik_console_user` 增加 MFA 字段并新增 `erik_mfa_recovery_code`/`erik_mfa_challenge`；标准库 RFC 6238 TOTP（±1 步窗口、防重放）、一次性恢复码（哈希存储）、登录短时挑战 `/admin/api/v1/auth/mfa/verify`、Console `/console/account` 绑定/重绑/禁用/恢复码与管理员 MFA 重置（会话撤销、审计）；新增 `auditor` 审计员只读角色（审计/任务/诊断只读与合规报告/审计导出，写操作拒绝） |
| 租户保留、法务保留与审计链 | Alembic 0010 新增 `erik_tenant_retention_policy`/`erik_retention_run`/`erik_audit_archive` 与 `erik_runtime_audit_log` 链字段（`prev_hash`/`entry_hash`/`chain_seq`）；租户策略覆盖全局保留天数、dry-run、法务保留（原因/操作人/审批号/到期时间）；审计写入按租户追加 SHA-256 哈希链，提供校验 API/CLI（探测内容/链接篡改、缺行、重复序号）与不可覆盖外部归档 + manifest；合规报告扩展保留策略/链条/归档摘要 |
| 客户成功与租户生命周期 | trial/active/grace/suspended/terminated 状态矩阵与 `Tenant`/`TenantSubscription` 同步、同状态幂等、非法迁移 409、懒到期/宽限与系统审计；终止后双人审批数据销毁（前置备份、删除证明、可校验摘要）；6 因子可解释健康分与分节降级支持诊断；Console `/console/customer-success`、`/console/help` 与租户详情诊断入口 |
| LLM 治理与安全防护 | Alembic 0011 新增 `erik_prompt_template`/`erik_ai_eval_case`/`erik_ai_eval_run`/`erik_ai_feedback`；`erik_usage_event` 持久记录租户 UTC 月度 token/成本并支持全局/套餐/订阅配额覆盖、暂停订阅处理与 `LLM_BUDGET_EXCEEDED` 阻断（跨重启生效）；正则/启发式内容安全与间接提示词注入防护（标准/严格模式、输入输出长度、密钥脱敏、系统提示泄露与工具载荷拦截、审计）接入 AgentRunner/QA；Prompt 版本创建/发布/回滚、评测集/运行与反馈聚合 API |
| SLO、演练与事故 runbook | `app/slo.py` 提供 HTTP/调度/通知/备份 SLI、错误预算与 burn-rate、环境变量配置与缺失数据降级；`/metrics aiis_slo_*`、`GET /admin/api/v1/ops/slo`、CLI `slo report` 与告警去重；`db drill` 隔离执行备份→校验→恢复→完整性检查并输出 RPO/RTO JSON，`drill fault` 覆盖数据库不可用/调度异常/通知失败；监控资产新增 10 条告警与 26–29 面板，8 份 `docs/runbooks/` 事故处置手册 |
| Helm 与蓝绿发布 | `deploy/helm/ai-industry-saas/` 生产 Chart（非 root/只读根文件系统/seccomp/探针/资源/NetworkPolicy/PDB/HPA/TLS Ingress/内置或外部 PostgreSQL·Redis/Secret 引用/`values.schema.json`）；`scripts/deploy_blue_green.py` 支持干跑、目标槽克隆/更新、健康/指标/冒烟门禁、流量切换、观察与失败自动回滚、JSON 审计报告；`scripts/rotate_secrets.py` 只读 validate/plan 密钥轮换工具 |
| 服务托管兜底 | 平台缺失或受限能力由服务托管 H5/Web 表单、只读看板、问答页、消息中心、审批动作与定时扫描兜底，不改变行业包触发语义与验收结果；企业微信智能表格创建受限时提供模板生成/导入校验/确认接管向导 |
| 安全与可靠性审计加固（v2.11.0） | 平台回调验签 fail-closed（移除无签名回退）；生产拒绝 `REPLACE_ME` 占位符与 memory 适配器；托管表单数据范围/冻结租户读取限制；合规删除仅匹配身份/业务编号字段；备份错误表校验阻断恢复；Alembic 0012 审计链唯一序号 + PostgreSQL 锁；调度自动化走 WriteGate；自动化去重租户隔离；MFA 双因子与原子挑战；限额/恢复令牌原子化；通知 outbox 版本占用；`/metrics` 去租户标签并经 ingress 屏蔽；PostgreSQL 客户端与 PGPASSWORD；Compose/Helm/K8s 迁移 Job 与 `/livez` 探针；CI/Release 真实服务与 Helm 测试 |
| 多语言、删除策略、锁单与回滚（v2.12.0） | API JSON 错误默认英文（`Accept-Language`/`?lang=zh` 切换中文，错误目录覆盖测试）；删除操作均需二次确认：默认软删除（`record_status=cancelled/voided`），硬删除仅超级权限（`platform_admin`）且 `confirm_text` 必须等于记录 ID（409 `CONFIRM_REQUIRED`，非超级 403），覆盖托管 API、Admin API 与 Console 删除入口；审批提交锁定业务记录（Alembic 0013 `erik_record_lock`，重复提交/编辑/删除/动作 423 `RECORD_LOCKED`，通过/驳回/撤回释放，管理员解锁 `DELETE /admin/api/v1/tenants/{id}/record-locks/{entity_key}/{record_id}?confirm=true`）；独立审批提交 `POST /api/v1/approvals/{business_type}/{business_id}/submit`（校验实体角色/表单声明/记录存在与数据范围）；自动化动作链失败按 saga 逆序补偿；Alembic 0014 控制面账号唯一索引 `uq_console_user_tenant_username`、0015 持久幂等记录 `erik_idempotency_record`（跨进程幂等重放）；控制面备份支持 `CONTROL_PLANE_BACKUP_OFFSITE_CMD` 异地拷贝钩子（失败计入备份失败指标与审计，诊断可见），新增容灾/PITR/降级 runbook；平台回调按已安装资产重建表引用并支持失败重试语义，审批路由改用服务端记录字段、并发决策串行化，通知 outbox 去重使用数据库幂等占用；软删/硬删/合规删除/销毁检查法务保留；Compose 加载 `.env`，Helm 默认单副本 RWO/Recreate（HPA/PDB 默认关闭）并修复 migrate Job 网络策略标签、启动等待迁移、Redis 密码配置与 SMTP 出站；修复 SLO/LLM 预算/备份陈旧告警并新增 `aiis_db_ok`、`aiis_job_run_state_recent_failed`、`aiis_http_server_errors_total`；托管表单错误展示/必填布尔、控制台二次确认/语言持久化/no-store 缓存头修复 |

### 大模型支持与配置（国内外主流）

内置 22 个供应商预设（`app/v1/agents/provider_catalog.py`），覆盖国内外主流模型：

- **国际主流**：OpenAI（GPT）、Anthropic Claude、Google Gemini、Azure OpenAI、Mistral AI、Groq、xAI Grok
- **国内主流**：DeepSeek 深度求索、通义千问 Qwen（阿里云百炼）、智谱 GLM、月之暗面 Kimi、豆包 Doubao（火山方舟）、腾讯混元、百度文心 ERNIE（千帆）、MiniMax、讯飞星火、百川智能、零一万物 Yi
- **聚合 / 本地 / 自定义**：OpenRouter、硅基流动 SiliconFlow、Ollama（本地无需密钥）、自定义 OpenAI 兼容端点

配置方式（优先级从高到低）：

1. **管理后台 Console → 大模型**（`/console/llm`，平台管理员）：选择供应商，填写接口地址 Base URL、模型/部署名、API Key、超时与重试，可启用/停用。密钥支持 `env:变量名` 引用或明文提交后由服务端以 AES-256-GCM 加密保存（`llm_config` 表，Alembic 0003）；页面/API/审计仅显示掩码，不回显明文。
2. **管理 API**：`GET/PUT /admin/api/v1/llm-config`、`GET /admin/api/v1/llm-config/providers`（平台管理员）。
3. **环境变量 / 应用设置**：`LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY`（支持 `env:NAME`），或各供应商环境变量（如 `DEEPSEEK_API_KEY`、`DASHSCOPE_API_KEY`、`ZHIPU_API_KEY`、`MOONSHOT_API_KEY`、`ARK_API_KEY`、`OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`GEMINI_API_KEY`、`AZURE_OPENAI_API_KEY` 等）。
4. **供应商默认值**：未填写接口地址/模型时回退到预设默认地址与默认模型；Azure OpenAI 必须填写资源终结点（base_url）与部署名（model），Ollama 无需 API Key。

> 运行态优先使用控制台配置（启用时），其次环境变量/应用设置，最后供应商默认值；AI 问答与 Agent 运行时统一通过该顺序解析 Provider。国产生态多数提供 OpenAI 兼容接口，Azure 使用 `api-key` 头与 `/openai/deployments/{deployment}` 路径。

### 行业包（每包均包含）

- **数据表字典**：25-35 张表（核心业务表 + 行业支撑/基础表），字段/枚举/关联/校验/视图，通用支撑映射 B 表
- **流程与角色**：端到端流程、主状态机与异常路径、14-18 个角色及入口/数据范围/动态授权
- **表单与自动化**：26-32 个表单卡片、22-27 条自动化触发、通知与审批闭环
- **AI Agents**：8-9 个行业 Agent（巡检、提醒、摘要、建议、复盘、问答）
- **看板与防呆**：9-11 个看板、24-28 条防呆规则（编码/主数据/附件/数值/日期/扫码/状态机/审批/权限/AI 等）
- **初始化套用**：后台选行业时的预览清单、参数默认值、安装清单与验收清单

## 适用行业

已内置 14 个行业包，每个行业包可独立启用：

1. **纺织**：织造/印染/后整理，布号/订单主线，打样-采购-织造-印染-验布-出货
2. **3C**：消费电子/配件/智能硬件制造，工单主线，NPI-BOM-采购-IQC-SMT/组装-测试-出货-ECN/追溯
3. **充电器**：电源适配器/充电器/快充/无线充，批次主线，规格评审-采购-IQC-组装-老化安规-出货-认证追溯
4. **照明灯具**：LED 灯具/商业/户外/家居照明，订单主线，设计选型-采购-组装-老化光电测试-出货-工程安装
5. **家具**：定制/板式/实木/软体家具，订单主线，量尺-拆单-开料封边打孔-涂装组装-包装-配送安装
6. **设计**：品牌/平面/工业/空间/UI 设计服务，项目主线，商机提案-合同-立项-设计评审-交付验收-回款
7. **模具**：注塑/压铸/冲压/吹塑等模具制造，模号主线，设计-采购-加工-外发-交付全流程
8. **五金加工制造**：五金件下料/冲压/CNC/焊接/表面处理外协，加工单主线，图纸评审-采购-生产-质检-出货
9. **元器件**：电阻/电容/电感/连接器等电子元器件制造，订单主线，规格确认-采购-生产-电性能测试-质检-出货
10. **手工品**：木艺/陶艺/织绣等手工艺品定制，订单主线，需求确认-打样-备料-手作-质检-包装-出货
11. **玩具制造**：毛绒/塑胶/电子/益智玩具制造，订单主线，设计评审-采购-生产-安规测试-质检-出货-召回
12. **包装**：瓦楞纸箱/彩盒/包装袋/标签印刷制造，订单主线，设计打样-采购-印刷模切糊盒-质检-出货
13. **医疗器械**：医疗器械研发制造，订单主线，技术评审-采购-生产-灭菌-质检-放行-出货-不良事件
14. **服装**：服装设计打样与生产制造，订单主线，样衣确认-面辅料采购-裁剪车缝后整-质检-包装出货

后续可按行业包规范扩展更多行业。

## 请求周期

![请求周期](assets/diagrams/request-lifecycle.svg)

## 生命周期

![生命周期](assets/diagrams/lifecycle.svg)

## 项目目录说明

```text
ai-industry-saas/
├── README.md / README_EN.md      # 中文 / English 项目说明
├── app/                          # Python 3.12 + FastAPI 服务
│   ├── main.py                   # 应用工厂、路由挂载、/healthz、/metrics、Console 页面
│   ├── config.py / db.py / models.py / errors.py / constants.py
│   │                             # 配置、SQLAlchemy 会话、B1-B20 控制面模型、错误码、常量（含 API 版本常量）
│   ├── security.py / audit.py / secrets.py  # Console 密码/会话/RBAC、运行态审计、密钥引用 fail-closed 解析
│   ├── cache.py / crypto.py / ratelimit.py
│   │                             # JSON 缓存（单飞/负缓存/TTL 抖动，可选 Redis）、AES-256-GCM 载荷与快照加密、入站限流与出站令牌桶
│   ├── adapters/                 # 平台适配层 S9 契约与实现（跨版本共享）
│   │   ├── base.py / capabilities.py / registry.py
│   │   ├── memory.py             # 内存适配器（开发/测试/演示默认）
│   │   ├── dingtalk.py           # 钉钉参考适配器（可注入 InMemory/HTTP 网关）
│   │   ├── feishu.py / feishu_gateway.py   # 飞书适配器（可注入 InMemory/HTTP 网关）
│   │   └── wecom.py / wecom_gateway.py     # 企业微信适配器（智能表格变通 + 能力矩阵兜底）
│   ├── v1/                       # v1 业务目录（与 /api/v1、/admin/api/v1 对应；v2 平行新增 app/v2）
│   │   ├── __init__.py           # v1 版本标识
│   │   ├── api/                  # v1 HTTP API
│   │   │   ├── auth.py           # /admin/api/v1/auth/* 登录/登出/当前用户
│   │   │   ├── admin.py          # /admin/api/v1/*：行业包校验/发布、租户、预览/安装/激活/健康检查、能力矩阵
│   │   │   ├── pack_lifecycle.py # /admin/api/v1/*：覆盖层、同包升级、受控切换、归档清理、漂移对账
│   │   │   ├── console_admin.py  # /admin/api/v1/*：审计查询、平台凭据、任务/告警、Agent 运行记录、看板/问答洞察
│   │   │   ├── llm_config.py     # /admin/api/v1/llm-config：大模型配置读写与供应商目录
│   │   │   ├── imports.py        # /admin/api/v1/*：INIT7 初始导入模板 / dry-run / 批次导入
│   │   │   ├── compliance.py     # /admin/api/v1/*：B16 数据请求、租户备份/校验/恢复
│   │   │   ├── forms.py          # 托管表单/附件/字典/厂历/看板/问答页面与 /api/v1/* 接口
│   │   │   ├── callbacks.py      # POST /api/v1/platform/{platform}/callback 统一回调入口
│   │   │   ├── qa.py             # POST /api/v1/qa/ask、/api/v1/qa/feedback
│   │   │   └── deps.py / utils.py
│   │   ├── pack/                 # 行业包引擎 S10
│   │   │   ├── manifest.py / validator.py / registry.py / installer.py / base_tables.py / snapshot.py
│   │   │   ├── override.py       # B20 租户覆盖层（校验/审批/应用/回滚/升级兼容）
│   │   │   ├── upgrade.py        # IP7 同包升级（diff/快照/增量应用/补偿/回滚）
│   │   │   ├── switch.py         # SW1-SW10 受控切换与归档清理
│   │   │   ├── drift.py          # 健康漂移巡检/每日对账/修复建议
│   │   │   └── imports.py        # INIT7 初始导入（模板/校验/批次写入/幂等/补偿/B12）
│   │   ├── flow/                 # 流程与写回框架
│   │   │   ├── state_machine.py / write_gate.py / records.py
│   │   │   └── notifications.py / channels.py / approval.py / automation.py / callbacks.py / callback_security.py
│   │   ├── agents/               # Agent 运行时与工具网关
│   │   │   ├── tools.py / providers.py / provider_catalog.py / runner.py / qa.py
│   │   │   # provider_catalog.py：22 个国内外 LLM 供应商预设（OpenAI/Claude/Gemini/DeepSeek/Qwen/GLM/Kimi/豆包等）
│   │   ├── tenants.py            # 租户服务
│   │   ├── hosted_forms.py       # 服务托管表单/看板/问答页（含看板 60s 缓存、单飞防击穿、TTL 抖动、可选 Redis 与数据范围过滤）
│   │   ├── llm_config.py         # 大模型配置服务：加密存储/掩码/优先级解析/Console `/console/llm` 路由
│   │   ├── backup_runner.py      # 自动租户备份/保留期清理维护循环（多实例全局锁 + 备份失败隔离 + 过期快照清理）
│   │   ├── scheduler_runner.py   # 生产调度 Worker（通知/自动化/审批超时/漂移巡检 + 全局锁/租约心跳 + 状态/指标）
│   │   ├── scheduler_queue.py    # 持久调度任务队列（去重入队/租约领取/并发限制/重试退避/死信/历史/手工重跑）
│   │   ├── runtime_switches.py   # 运行时功能开关覆盖（数据库持久化、缓存刷新、审计与无需重启生效）
│   │   ├── console_ops.py        # Console 通知渠道健康/失败重放与自动化规则管理服务及页面路由
│   │   ├── billing.py / billing_support.py # 套餐/租户订阅/用量幂等计量/配额检查/账单导出（Alembic 0007）
│   │   ├── impersonation.py / hosted_security.py # 受控 impersonation、托管 token 撤销与表单 nonce（Alembic 0008）
│   │   ├── console_tasks.py / console_diagnostics.py / console_billing.py # Console 任务告警中心、系统诊断与计费页面
│   │   ├── console_i18n.py       # Console 基础中英 i18n
│   │   ├── mfa.py                # TOTP MFA、恢复码与登录短时挑战（Alembic 0009）
│   │   ├── retention_policy.py / audit_chain.py / audit_archive.py # 租户保留策略、法务保留、审计哈希链与外部归档（Alembic 0010）
│   │   ├── ai_governance.py / agents/safety.py # Prompt 版本、评测集/反馈、内容安全与注入防护（Alembic 0011）
│   │   ├── customer_success*.py  # 客户成功生命周期、健康分、支持诊断与销毁审批
│   │   ├── slo.py / drill.py / fault_drill.py # SLO 错误预算、备份恢复演练与故障注入演练
│   │   ├── console_customer_success.py # Console 客户成功中心与帮助中心页面
│   │   ├── pack/inspection_cursor.py # 巡检/对账增量游标
│   │   ├── obs_metrics.py        # 适配器/通知/备份/调度/错误可观测性计数器
│   │   ├── llm_usage.py          # LLM token/成本/月度统计与预算保护计数器
│   │   ├── platform_credentials.py # 平台凭据运行时解析（tenant 覆盖 global、secret_ref 解析、按租户构造 HTTP adapter）
│   │   ├── db_backup.py          # 控制面数据库备份（SQLite 在线备份 / PostgreSQL pg_dump）与备份校验
│   │   ├── compliance_audit.py   # 审计导出（JSON/CSV、PII 脱敏、SHA-256）与合规摘要报告
│   │   ├── data_classification.py # 字段分级与 PII/敏感文本脱敏工具
│   │   ├── api/console_ops.py    # 渠道健康/重放与自动化规则管理 API
│   │   ├── console_lifecycle.py  # Console 租户向导/详情/升级/切换/覆盖层/归档/漂移页面路由
│   │   ├── console_admin.py      # Console 审计/凭据/任务/Agent 运行/看板问答洞察页面路由与查询服务
│   │   ├── console_import.py     # Console 初始导入页面路由
│   │   ├── console_wecom.py      # Console 企业微信模板导入向导页面路由
│   │   ├── compliance.py         # B16 数据请求与租户备份/恢复服务
│   │   ├── feature_switches.py   # 9 项业务关停开关注册、路径匹配与服务级守卫
│   │   ├── retention.py          # 控制面运行态保留期清理（会话/审计/终态任务/终态调度任务）
│   │   ├── wecom_template*.py    # 企业微信智能表格模板生成/导入校验/确认接管服务
│   │   └── api/messages.py / api/approvals.py  # 托管消息中心/通知偏好/通知已读与托管审批查询/动作 API
│   └── console_templates/        # Jinja2 页面（Console + console_llm + tenant_wecom_template + hosted_messages + 托管表单/看板/问答页）
├── packs/                        # 14 个行业包（统一结构：manifest + 定义 YAML + prompts + tests）
│   ├── text/                     # 纺织 TEXT（31 表 / 16 角色 / 32 表单 / 24 自动化 / 8 Agent / 9 看板 / 24 防呆）
│   ├── cons/                     # 3C CONS（35 表 / 17 角色 / 30 表单 / 26 自动化 / 9 Agent / 10 看板 / 28 防呆）
│   ├── chgr/                     # 充电器 CHGR（32 表 / 18 角色 / 32 表单 / 27 自动化 / 9 Agent / 11 看板 / 26 防呆）
│   ├── light/                    # 照明灯具 LIGHT（29 表 / 17 角色 / 30 表单 / 26 自动化 / 9 Agent / 10 看板 / 28 防呆）
│   ├── furn/                     # 家具 FURN（31 表 / 18 角色 / 32 表单 / 27 自动化 / 9 Agent / 11 看板 / 28 防呆）
│   ├── dsgn/                     # 设计 DSGN（26 表 / 14 角色 / 29 表单 / 25 自动化 / 9 Agent / 10 看板 / 26 防呆）
│   ├── hw/                       # 五金加工制造 HW（23 表 / 12 角色 / 26 表单 / 20 自动化 / 6 Agent / 7 看板 / 12 防呆）
│   ├── comp/                     # 元器件 COMP（24 表 / 12 角色 / 26 表单 / 20 自动化 / 6 Agent / 7 看板 / 12 防呆）
│   ├── craft/                    # 手工品 CRAFT（22 表 / 12 角色 / 26 表单 / 20 自动化 / 6 Agent / 7 看板 / 12 防呆）
│   ├── toy/                      # 玩具制造 TOY（24 表 / 12 角色 / 26 表单 / 20 自动化 / 6 Agent / 7 看板 / 12 防呆）
│   ├── pkg/                      # 包装 PKG（22 表 / 12 角色 / 26 表单 / 20 自动化 / 6 Agent / 7 看板 / 12 防呆）
│   ├── med/                      # 医疗器械 MED（23 表 / 12 角色 / 26 表单 / 20 自动化 / 6 Agent / 7 看板 / 12 防呆）
│   ├── garm/                     # 服装 GARM（22 表 / 12 角色 / 26 表单 / 20 自动化 / 6 Agent / 7 看板 / 12 防呆）
│   └── mold/                     # 模具 MOLD（25 表 / 14 角色 / 26 表单 / 22 自动化 / 8 Agent / 9 看板 / 24 防呆）
├── alembic/                      # Alembic 环境与控制面迁移（0001 初始 + 0002 pack_archive + 0003 llm_config + 0004 erik_ 表前缀 + 0005 scheduler_task_queue + 0006 runtime_feature_switches + 0007 billing + 0008 security + 0009 mfa + 0010 compliance + 0011 ai_governance）
├── install.sh                    # 一键安装脚本（本地 SQLite / Docker Compose，生成安全 .env、迁移并启动）
├── tests/                        # 976+ 项测试（含 PostgreSQL/Redis 集成按环境跳过；契约/引擎/P4 生命周期/INIT7 导入/Console/通知/合规备份恢复/性能/安全加固/LLM 多供应商与配置/混淆发布/7 包真实 E2E/OpenAPI 迁移/保留期清理/网关巡检/企微模板向导/业务关停开关/调度队列/生产加固/凭据运行时/账号安全/托管消息审批/合规导出/可观测性/部署清单/计费订阅配额/安全隔离/平台韧性/Console 任务中心与诊断/PostgreSQL 16 集成/MFA 与审计员/保留与审计链/AI 治理/客户成功/SLO 与演练/Helm 与蓝绿发布/集成测试）
├── docs/                         # 方案 / 行业包 / 详细功能设计 / 运维手册 / 事故 runbook（runbooks/）
├── assets/pet/                   # 项目宠物独立图集（zh/ 与 en/）
├── assets/diagrams/              # README SVG 图：架构设计 / 功能设计 / 请求周期 / 生命周期
├── scripts/                      # 发布辅助脚本（校验/迁移守卫/构建期混淆/蓝绿发布/密钥轮换）
├── deploy/k8s/                   # K8s 安全部署清单（非 root/只读根文件系统/探针/NetworkPolicy/PDB/HPA/Ingress/Kustomize）
├── deploy/helm/                  # 生产级 Helm Chart（安全基线/探针/NetPol/PDB/HPA/TLS Ingress/内置或外部 PG·Redis/values.schema.json）
├── deploy/monitoring/            # Prometheus 告警规则、Grafana 面板与指标说明
├── Dockerfile / docker-compose.yml   # API / PostgreSQL 16 / Redis（API_PORT 可配置、安全必填密钥）
├── requirements.txt / requirements-dev.txt / pyproject.toml
├── .env.example / .gitignore
└── .github/workflows/ci.yml + release.yml  # 质量/集成/安全扫描/镜像构建与发布流水线
```

## 安装与使用

### 一键安装（推荐）

Linux / macOS / WSL 可执行一条命令完成安装、生成强随机密钥与管理员初始密码、创建虚拟环境、安装依赖、校验迁移、初始化数据库并启动服务：

```bash
curl -fsSL https://raw.githubusercontent.com/erikwang2013/ai-industry-saas/main/install.sh | bash
```

也可以克隆仓库后执行：

```bash
git clone https://github.com/erikwang2013/ai-industry-saas.git
cd ai-industry-saas
./install.sh
```

常用选项：

```bash
./install.sh --docker                  # Docker Compose（PostgreSQL 16 + Redis + API，自动生成生产 .env）
./install.sh --port 8000 --host 0.0.0.0
./install.sh --no-start                # 本地只安装并迁移 / Docker 只构建镜像，不启动服务
./install.sh --foreground              # 本地前台运行（默认后台启动并等待 /healthz）
./install.sh --dir /opt/ai-industry-saas
./install.sh --dry-run                 # 只查看安装计划
./install.sh --help
```

脚本会：

1. 生成 `.env`（权限 600；强随机 `SECRET_KEY`、`BOOTSTRAP_ADMIN_PASSWORD`、`SNAPSHOT_ENCRYPTION_KEY`；已有 `.env` 不覆盖）
2. 本地模式创建 `.venv` 并安装 `requirements.txt`（优先 `uv`，其次 Python 3.12 `venv`），执行 `scripts/migration_guard.py check` 与 `alembic upgrade head`
3. 本地模式后台启动服务并等待 `/healthz`；Docker 模式执行 `docker compose up -d --build`
4. 打印 Console 地址、管理员账号与初始密码（登录后请立即修改）

本地后台模式停止：`kill $(cat data/server.pid)`；日志：`data/server.log`。Windows 建议使用 WSL2 / Git Bash 执行本地脚本，或安装 Docker Desktop 后在仓库目录执行 `./install.sh --docker`。

### 1. 环境要求

- Python 3.12+（推荐使用 `uv` 管理虚拟环境）
- SQLite（默认，零配置）或 PostgreSQL 16（生产 / Docker 推荐）
- 可选：Docker + Docker Compose
- 本地开发/测试默认 `ADAPTER_MODE=memory`（生产环境拒绝 memory），无需钉钉 / 企业微信 / 飞书账号即可跑通行业包安装、激活与业务流程

### 2. 本地安装

```bash
git clone https://github.com/erikwang2013/ai-industry-saas.git
cd ai-industry-saas

# 推荐：uv 创建虚拟环境并安装依赖
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -r requirements-dev.txt

# 或使用标准 venv + pip
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
```

复制环境变量模板，并按需修改 `SECRET_KEY`、`BOOTSTRAP_ADMIN_PASSWORD`、`DATABASE_URL` 等：

```bash
cp .env.example .env
mkdir -p data
```

主要配置项：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./data/runtime.db` | 运行态库；生产示例 `postgresql+psycopg://aiis:aiis@localhost:5432/aiis` |
| `SECRET_KEY` | `change-me-in-production` | 会话与签名密钥，生产环境必须替换 |
| `BOOTSTRAP_ADMIN_USERNAME` / `BOOTSTRAP_ADMIN_PASSWORD` | `admin` / `admin123456` | 首次启动创建的平台管理员，请立即修改 |
| `ADAPTER_MODE` | `memory`（开发/测试；生产拒绝） | `memory` 内存适配器 / `dingtalk` 钉钉 / `feishu` 飞书 / `wecom` 企业微信适配器 |
| `LLM_PROVIDER` | `anthropic` | 大模型供应商预设（`openai`/`anthropic`/`gemini`/`deepseek`/`qwen`/`zhipu`/`moonshot`/`doubao`/`hunyuan`/`ernie`/`ollama` 等，见 Console `/console/llm`；与控制台配置同时存在时控制台优先） |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | 空 | 大模型接口地址、模型与密钥（密钥支持 `env:变量名`；也可使用供应商专属环境变量如 `DEEPSEEK_API_KEY`/`DASHSCOPE_API_KEY`） |
| `FEATURE_*_ENABLED` / `RETENTION_ENABLED` | `true` | 9 项业务关停开关与保留期清理配置（详见下方配置说明） |

### 3. 启动与验证

```bash
# 运行全量测试（pytest -q -rs；CI 随 push/PR 自动运行，安装 Helm 并启动 PostgreSQL/Redis 服务；Release verify 同样启用真实服务测试）
.venv/bin/pytest -q -rs

# 控制面数据库迁移（Alembic 0001..0015（含 0012 audit_chain_unique、0013 record_lock、0014 console_user_unique_index、0015 idempotency_record）；SQLite 默认）
.venv/bin/alembic upgrade head

# 启动服务（默认 http://127.0.0.1:8000）
.venv/bin/python -m app.cli serve --host 127.0.0.1 --port 8000
```

首次启动会自动建表、写入平台能力矩阵，并创建平台管理员 `admin`（默认密码 `admin123456`，请立即修改）。启动后访问：

- 管理后台：`http://127.0.0.1:8000/console/login`
- 健康检查：`http://127.0.0.1:8000/healthz`
- 运行指标：`http://127.0.0.1:8000/metrics`

本地停止服务按 `Ctrl+C`。

### 4. Docker 部署

```bash
# 按需在 .env 或 shell 中设置 SECRET_KEY、POSTGRES_PASSWORD、BOOTSTRAP_ADMIN_PASSWORD 等
docker compose up --build -d

# 查看状态与日志
docker compose ps
docker compose logs -f api

# 停止并移除容器（保留 pgdata 数据卷）
docker compose down
```

`docker compose` 会启动 API（8000 端口）和 PostgreSQL 16，数据持久化在 `pgdata` 卷。也可单容器运行（默认 SQLite，数据目录挂载到卷）：

```bash
docker build -t ai-industry-saas .
docker run -d --name aiis -p 8000:8000 --env-file .env -v aiis-data:/app/data ai-industry-saas
```

注意：容器内使用 SQLite 时需挂载 `/app/data`；连接外部 PostgreSQL 时在 `.env` 设置 `DATABASE_URL`。

### 5. 首次使用流程（选行业开通）

服务启动后打开 `http://127.0.0.1:8000/console/login`，或使用 CLI/HTTP API：

1. **校验并发布行业包**（以 CONS（3C）为例）：
   ```bash
   .venv/bin/python -m app.cli pack validate packs/cons
   .venv/bin/python -m app.cli pack publish packs/cons
   ```
2. **创建租户**（平台可选 `dingtalk` / `wecom` / `feishu`；响应中的 `data.id` 即后续 `<TENANT_ID>`）：
   ```bash
   curl -s -c /tmp/aiis.cookie -X POST http://127.0.0.1:8000/admin/api/v1/auth/login \
     -H 'Content-Type: application/json' \
     -d '{"username":"admin","password":"admin123456"}'
   curl -s -b /tmp/aiis.cookie -X POST http://127.0.0.1:8000/admin/api/v1/tenants \
     -H 'Content-Type: application/json' \
     -d '{"tenant_code":"demo","name":"演示租户","platform":"dingtalk","platform_tenant_key":"corp-demo"}'
   ```
3. **安装预览**（返回 `confirm_token`、资源清单、能力兜底项与回滚计划；不写平台）：
   ```bash
   curl -s -b /tmp/aiis.cookie -X POST http://127.0.0.1:8000/admin/api/v1/tenants/<TENANT_ID>/pack-preview \
     -H 'Content-Type: application/json' -d '{"pack_id":"CONS","version":"1.0.0"}'
   ```
4. **确认安装**（替换 `<CONFIRM_TOKEN>`；需要幂等键）：
   ```bash
   curl -s -b /tmp/aiis.cookie -X POST http://127.0.0.1:8000/admin/api/v1/tenants/<TENANT_ID>/pack-install \
     -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-install-1' \
     -d '{"pack_id":"CONS","version":"1.0.0","params":{},"confirm_token":"<CONFIRM_TOKEN>","idempotency_key":"demo-install-1"}'
   ```
5. **自检并激活**（`<OPERATION_ID>` 取安装响应中的 `operation_id`）：
   ```bash
   curl -s -b /tmp/aiis.cookie http://127.0.0.1:8000/admin/api/v1/pack-operations/<OPERATION_ID>/health
   curl -s -b /tmp/aiis.cookie -X POST http://127.0.0.1:8000/admin/api/v1/tenants/<TENANT_ID>/activate \
     -H 'Content-Type: application/json' -d '{"operation_id": <OPERATION_ID>}'
   ```
   激活后租户状态变为 `active`，绑定 `CONS@1.0.0`，可查看健康检查：
   `GET /admin/api/v1/tenants/<TENANT_ID>/health`。

### 6. 业务入口与接口

> **API 版本化**：所有 JSON API 统一带版本前缀——服务 API 为 `/api/v1/*`，Console 管理 API 为 `/admin/api/v1/*`（版本常量见 `app/constants.py` 的 `API_PREFIX` / `ADMIN_API_PREFIX`）。业务代码目录同步版本化：v1 API 路由位于 `app/v1/api/`，v1 业务服务位于 `app/v1/pack/`、`app/v1/flow/`、`app/v1/agents/`，跨版本共享内核（配置/模型/适配器/审计）保留在 `app/`；后续 v2 平行新增 `app/v2/`。`/healthz`、`/metrics`、Console 页面（`/console/*`）与服务托管 HTML 页面（`/f/*`、`/dashboard/*`、`/qa/*`）不带版本前缀。

- **Console**：`/console/login` 登录后查看概览、租户、行业包、操作记录、审计、平台凭据、大模型配置、任务告警（`/console/`、`/console/tenants`、`/console/packs`、`/console/operations`、`/console/audit`、`/console/credentials`、`/console/llm`、`/console/jobs`）；租户详情页 `/console/tenants/{id}` 集成选行业向导、初始导入、安装进度与自检、同包升级、受控切换、租户覆盖层、归档清理、漂移巡检、Agent 运行记录与看板/问答洞察；企业微信租户另提供 `/console/tenants/{id}/wecom-template` 模板导入向导。`/console/llm` 支持配置大模型供应商、接口地址、模型、API Key（`env:` 引用或加密保存）、超时与重试。
- **服务托管页面**（需表单令牌，平台 OAuth 免登待接入）：
  - 表单：`/f/{tenant_code}/{form_code}?token=...`
  - 只读看板：`/dashboard/{tenant_code}/{dashboard_code}?token=...`
  - AI 问答：`/qa/{tenant_code}?token=...`
  - 消息中心：`/messages/{tenant_code}?token=...`
- **服务 API**：
  - 表单 schema/提交/动作：`GET /api/v1/forms/{form_code}/schema`、`POST /api/v1/forms/{form_code}/submit`、`POST /api/v1/forms/{form_code}/actions/{action}`
  - 附件：`POST /api/v1/attachments`、`GET /api/v1/attachments/{id}/download`
  - 字典/厂历/元数据/看板：`/api/v1/meta/*`、`/api/v1/work-calendar`、`/api/v1/dashboards/{code}/data`
  - 平台回调：`POST /api/v1/platform/{platform}/callback`
  - AI 问答：`POST /api/v1/qa/ask`、`POST /api/v1/qa/feedback`（`X-Form-Token` 或 `Authorization: Bearer <token>`）
  - 消息与偏好：`GET /api/v1/notifications`、`POST /api/v1/notifications/{id}/read`、`GET/PUT /api/v1/me/notification-preferences`
  - 托管审批：`GET /api/v1/approvals/{business_type}/{business_id}`、`POST /api/v1/approvals/{business_type}/{business_id}/{action}`（approve/reject/transfer/withdraw）
  - 健康与指标：`GET /healthz`、`GET /metrics`
- **Console 管理 API（行业包生命周期，P4）**：
  - 租户覆盖层：`GET/POST /admin/api/v1/tenants/{tenant_id}/pack-overrides`、`POST /admin/api/v1/pack-overrides/{id}/approve|rollback`、`GET /admin/api/v1/tenants/{tenant_id}/pack-overrides/upgrade-compat`
  - 同包升级：`POST /admin/api/v1/tenants/{tenant_id}/pack-upgrade/preview|execute`、`POST /admin/api/v1/tenants/{tenant_id}/pack-upgrade/{op_id}/rollback`
  - 受控切换：`POST /admin/api/v1/tenants/{tenant_id}/pack-switch/requests`、`GET|POST /admin/api/v1/pack-switch/{op_id}/impact`、`POST /admin/api/v1/pack-switch/{op_id}/approve|reject|freeze|snapshot|archive|install|mapping-preview|migrate|activate|rollback`
  - 归档与清理：`GET /admin/api/v1/archives`、`POST /admin/api/v1/archives/{id}/cleanup-request|cleanup-approve|cleanup`
  - 漂移与对账：`GET /admin/api/v1/tenants/{tenant_id}/drift`、`POST /admin/api/v1/tenants/{tenant_id}/drift/inspect`、`GET|POST /admin/api/v1/tenants/{tenant_id}/reconcile`
- **Console 管理 API（运营与合规）**：
  - 审计/凭据/任务/Agent：`GET /admin/api/v1/audit-logs`、`GET/POST/PUT/DELETE /admin/api/v1/platform-credentials`、`GET /admin/api/v1/jobs`、`POST /admin/api/v1/jobs/{id}/retry`、`GET /admin/api/v1/tenants/{id}/agent-runs`、`GET /admin/api/v1/tenants/{id}/insights`
  - 账号与用户管理：`POST /admin/api/v1/auth/change-password`、`GET /admin/api/v1/auth/sessions`、`POST /admin/api/v1/auth/revoke-sessions`、`GET/POST /admin/api/v1/console-users`、`PUT/DELETE /admin/api/v1/console-users/{id}`（仅平台管理员，含最后管理员/自停用保护与审计；Console 页面 `/console/account`、`/console/users`）
  - 调度任务队列：`GET /admin/api/v1/scheduler-tasks`（筛选/分页）、`POST /admin/api/v1/scheduler-tasks/{task_id}/retry`（仅平台管理员，记录审计）
  - 审计导出与合规报告：`GET /admin/api/v1/audit-logs/export`（`format=json|csv`、租户/日期/action/result/limit 过滤、PII 脱敏、sha256）、`GET /admin/api/v1/compliance/report`
  - 运行时功能开关：`GET /admin/api/v1/feature-switches`、`PUT/DELETE /admin/api/v1/feature-switches/{key}`（平台管理员，运行时覆盖并写审计，无需重启；Console `/console/switches`）
  - 渠道健康/失败重放与自动化规则：`GET /admin/api/v1/tenants/{id}/notification-channels/health`、`GET /admin/api/v1/tenants/{id}/notification-outbox`、`POST /admin/api/v1/tenants/{id}/notification-outbox/{record_id}/replay`、`POST .../notification-outbox/replay-failed`、`GET /admin/api/v1/tenants/{id}/automations`、`PUT .../automations/{rule_code}`（Console `/console/channels`、`/console/automations`）
  - 大模型配置：`GET/PUT /admin/api/v1/llm-config`、`GET /admin/api/v1/llm-config/providers`（平台管理员；Key 仅返回掩码/`env:` 引用）
  - 初始导入：`GET /admin/api/v1/tenants/{id}/import/template/{entity}`、`POST .../import/dry-run`、`POST .../import`
  - 企业微信模板导入向导：`GET /admin/api/v1/tenants/{id}/wecom-template`、`GET .../wecom-template/export`、`POST .../wecom-template/validate`、`POST .../wecom-template/takeover`（Console 页面 `/console/tenants/{id}/wecom-template`）
  - 数据请求与备份：`GET/POST /admin/api/v1/tenants/{id}/data-requests`、`POST .../data-requests/{req_id}/approve|reject|execute`、`POST /admin/api/v1/tenants/{id}/backup`、`GET /admin/api/v1/snapshots/{snapshot_id}/verify`、`POST .../backup/{snapshot_id}/restore-dry-run|restore`
- **CLI**：
  ```bash
  .venv/bin/python -m app.cli pack validate packs/cons
  .venv/bin/python -m app.cli pack publish packs/cons
  .venv/bin/python -m app.cli pack health <tenant_id>
  .venv/bin/python -m app.cli pack drift <tenant_id>
  .venv/bin/python -m app.cli pack reconcile <tenant_id>
  .venv/bin/python -m app.cli retention run
  .venv/bin/python -m app.cli scheduler run
  .venv/bin/python -m app.cli scheduler status
  .venv/bin/python -m app.cli scheduler tasks --status dead --limit 50
  .venv/bin/python -m app.cli scheduler retry <task_id>
  .venv/bin/python -m app.cli db backup --output /backup/runtime.dump
  .venv/bin/python -m app.cli db verify --input /backup/runtime.dump
  .venv/bin/python -m app.cli db backups --dir /backup
  .venv/bin/python -m app.cli db restore --input /backup/runtime.dump --target-url sqlite:///./data/restored.db --confirm-restore
  .venv/bin/python -m app.cli tenant list
  .venv/bin/python -m app.cli tenant backup <tenant_id>
  .venv/bin/python -m app.cli tenant verify-backup <snapshot_id>
  .venv/bin/python -m app.cli tenant restore-dry-run <tenant_id> <snapshot_id>
  .venv/bin/python -m app.cli tenant restore <tenant_id> <snapshot_id> --confirm-token <TOKEN>
  ```

### 7. 配置与适配器

- 环境变量见 [`.env.example`](.env.example)：`DATABASE_URL`、`SECRET_KEY`、`CONFIRM_TOKEN_TTL_SECONDS`、平台凭据引用、`ADAPTER_MODE`、`LLM_PROVIDER` 等。
- `ADAPTER_MODE=memory`（开发/测试默认；生产拒绝）：本地内存适配器，用于开发/测试/演示；租户数据按命名空间隔离。
- `ADAPTER_MODE=dingtalk|feishu|wecom`：对应平台适配器（均提供可注入 InMemory/HTTP 网关并通过同一 S9 契约测试，支持 `update_field`/`update_table`；三平台 HTTP 网关均已实现 `inspect_assets` 分页巡检：核心分节 tables/fields/按需 records 失败向上传播为 `ADAPTER_INSPECTION_FAILED`，可选分节 views/forms/permissions/users/departments/automations/dashboards/approvals 失败写入 `snapshot.errors` 并由 Drift/health 报 `ADAPTER_INSPECTION_PARTIAL`（不误报缺失）；records 默认按需拉取，对账仅拉 outbox；真实开放平台 API 端点、签名/事件加密与凭据需按 P0 能力矩阵与沙箱核实后配置）。
- 生产配置校验与容器安全：`APP_ENV=production` 启动时 fail-fast 校验 `SECRET_KEY`（≥16 位非默认且非 `REPLACE_ME` 占位符）、`BOOTSTRAP_ADMIN_PASSWORD`（非默认、≥8 位且非纯数字/占位符）、启用自动备份时的 `SNAPSHOT_ENCRYPTION_KEY`、启用 `API_ENCRYPTION_ENABLED` 时的 `API_ENCRYPTION_KEY`、真实 `ADAPTER_MODE`（拒绝 memory）；Compose/Helm/K8s 通过迁移 Job 执行 Alembic（`DB_AUTO_INIT=false`），探针使用 `/livez` 与 `/healthz`；Dockerfile 以非 root 用户 `app` 运行并收紧应用目录写权限；`docker-compose.yml` 要求显式提供 `POSTGRES_PASSWORD`/`SECRET_KEY`/`BOOTSTRAP_ADMIN_PASSWORD`/`SNAPSHOT_ENCRYPTION_KEY`/`REDIS_PASSWORD`，Redis 启用 AOF 持久化与 `requirepass`。
- 结构化日志与请求指标：`LOG_LEVEL`（默认 `INFO`）、`LOG_FORMAT=text|json`（生产 compose 默认 `json`，JSON 行含 `request_id/method/path/status/duration_ms`）、`LOG_REQUESTS`（默认 `true`）；`/healthz` 返回应用 `version` 与 `core_version`，`/metrics` 增加 `aiis_http_request_duration_seconds_sum`/`aiis_http_request_duration_seconds_count`。
- 生产调度与维护锁：`SCHEDULER_ENABLED`（默认 `true`）、`SCHEDULER_INTERVAL_SECONDS`（默认 `0`，回退 `SCHEDULER_SCAN_INTERVAL_MINUTES × 60`，默认 600s）、`SCHEDULER_LOCK_TTL_SECONDS`（默认 `1800`）；调度 Worker 按租户执行通知外发、自动化扫描、审批超时与漂移巡检，租约 heartbeat 自动续期；`/healthz` 暴露 `scheduler` 状态与循环计数，`/metrics` 提供 `aiis_scheduler_running`/`aiis_scheduler_loops_total`/`aiis_feature_enabled` 等；CLI `scheduler run`/`scheduler status`/`scheduler tasks`/`scheduler retry`；备份/预留期维护循环使用 `maintenance:global` 全局锁与租约 heartbeat。
- 调度任务队列：`SCHEDULER_TENANT_CONCURRENCY`（默认 `1`）、`SCHEDULER_MAX_ATTEMPTS`（默认 `3`）、`SCHEDULER_RETRY_BASE_SECONDS`（默认 `30`）、`SCHEDULER_TASK_TIMEOUT_SECONDS`（默认 `60`）、`SCHEDULER_TASK_LEASE_TTL_SECONDS`（默认 `300`）、`SCHEDULER_DEDUPE_BUCKET_SECONDS`（默认 `60`）；表 `erik_scheduler_task`，状态 `pending/running/succeeded/failed/dead`，死信 `dead` 置 `alert_flag`。
- 可观测性与监控：`LOG_LEVEL`/`LOG_FORMAT=text|json`/`LOG_REQUESTS`；`traceparent` 解析与 `X-Trace-ID`；`/metrics` 新增 `aiis_build_info`、`aiis_process_start_time_seconds`、`aiis_job_run_state_total{status}`/`aiis_job_alert_total`、`aiis_pack_snapshot_total/bytes`、`aiis_runtime_audit_log_total`、`aiis_scheduler_last_run_timestamp_seconds`/`aiis_scheduler_last_finish_timestamp_seconds`；监控资产见 `deploy/monitoring/alerts.yml` 与 `grafana-dashboard.json`。
- 安全响应头与密钥引用：Console/Admin API 写请求校验 Origin/Referer 同源（跨站 403 `CSRF_FAILED`，配合 SameSite=Lax），统一返回 nosniff/X-Frame-Options/Referrer-Policy/Permissions-Policy/COOP/CSP（生产追加 HSTS）；`env:` 以外的 `vault:/kms:/secret:` 引用在当前未配置解析器时 fail-closed 并告警（KMS/Vault 接入见 P9-SEC-01）；平台凭据表支持租户覆盖全局运行时解析（credential_key 约定：钉钉 `app_key/app_secret`、飞书 `app_id/app_secret/app_token`、企微 `corp_id/secret/callback_token/encoding_aes_key`），解析结果在非 memory 模式构造对应 HTTP adapter。
- 控制面数据库备份：`python -m app.cli db backup --output <path>` 支持 SQLite 在线备份与 PostgreSQL `pg_dump --format=custom`；`db verify --input <path>` 校验 SQLite `integrity_check` 或 PostgreSQL `pg_restore --list`；自动控制面备份由 `CONTROL_PLANE_BACKUP_ENABLED`（默认 `false`，生产 compose 默认 `true`）、`CONTROL_PLANE_BACKUP_DIR`（默认回退 `SNAPSHOT_DIR` 或 `data/control-plane-backups`）、`CONTROL_PLANE_BACKUP_RETENTION_DAYS`（默认 `30`）控制，与租户备份共用 `maintenance:global` 锁；异地拷贝可配置 `CONTROL_PLANE_BACKUP_OFFSITE_CMD`（每次成功后执行，环境变量 `AIIS_BACKUP_FILE`/`AIIS_BACKUP_BACKEND`，结果记录在 `control_plane_backup.offsite`）；容灾/PITR/降级步骤见 `docs/runbooks/disaster-recovery.md`。
- 业务关停开关（默认均为 `true`）：`FEATURE_FORMS_ENABLED`（托管表单与附件）、`FEATURE_DASHBOARDS_ENABLED`（看板）、`FEATURE_AI_ENABLED`（AI 问答/Agent）、`FEATURE_CALLBACKS_ENABLED`（平台回调）、`FEATURE_IMPORTS_ENABLED`（初始导入）、`FEATURE_COMPLIANCE_ENABLED`（数据请求/备份恢复 API）、`FEATURE_PACK_LIFECYCLE_ENABLED`（行业包生命周期写操作）、`FEATURE_WECOM_TEMPLATE_ENABLED`（企业微信模板导入向导）、`FEATURE_NOTIFICATIONS_ENABLED`（通知外发）；关闭后对应 HTTP 入口返回 503 `FEATURE_DISABLED`，`/healthz` 的 `features` 字段展示当前状态；通知开关仅暂停发件箱外发，重新开启后可补发。
- 保留期清理：`RETENTION_ENABLED`（默认 `true`）、`AUDIT_LOG_RETENTION_DAYS`（默认 `180`，0=不删）、`JOB_RUN_RETENTION_DAYS`（默认 `90`，0=不删；清理无告警终态任务）、`SESSION_RETENTION_DAYS`（默认 `0`，仅清理已过期会话）、`RETENTION_BATCH_SIZE`（默认 `5000`）；维护循环在备份或保留期任一启用时启动，备份失败不影响清理，也可手动执行 `retention run`（有错误时返回非零退出码）。
- 通知真实通道（可选，默认关闭走模拟）：`SMTP_HOST`、`SMTP_PORT`、`SMTP_USERNAME`、`SMTP_PASSWORD_REF`、`SMTP_FROM`、`SMTP_STARTTLS`、`SMTP_USE_SSL`、`SMTP_TIMEOUT_SECONDS`、`SMS_API_URL`、`SMS_API_KEY_REF`、`SMS_SENDER`。
- 安全与缓存相关开关（可选）：`REDIS_URL`（留空使用进程内缓存/限流）、`RATE_LIMIT_ENABLED`、`RATE_LIMIT_REQUESTS`、`RATE_LIMIT_WINDOW_SECONDS`、`RATE_LIMIT_AUTH_REQUESTS`、`RATE_LIMIT_AUTH_WINDOW_SECONDS`、`API_ENCRYPTION_ENABLED`、`API_ENCRYPTION_KEY`（AES-256-GCM 载荷加密）、`SNAPSHOT_ENCRYPTION_KEY`（备份快照落盘加密）、`CALLBACK_MAX_SKEW_SECONDS`、`PLATFORM_RATE_LIMIT_RPS`、`PLATFORM_RATE_LIMIT_BURST`、`PLATFORM_CIRCUIT_BREAKER_THRESHOLD`（默认 `5`）、`PLATFORM_CIRCUIT_BREAKER_RECOVERY_SECONDS`（默认 `30`）；平台 HTTP 网关在令牌桶/指数退避重试之外增加熔断（打开时返回 `PLATFORM_CIRCUIT_OPEN`，HTTP 503 + `Retry-After`）。
- 自动备份与恢复：`BACKUP_ENABLED`（默认 `true`）、`BACKUP_INTERVAL_SECONDS`（默认 `86400`，≤0 关闭）、`BACKUP_RETENTION_DAYS`（默认 `30`，自动租户备份过期清理，0 永久保留）、`SNAPSHOT_DIR`（默认 `data/snapshots`，Docker Compose 挂载 `api_data:/app/data` 持久化）。恢复执行 `restore` 前会自动生成当前状态的 pre-restore 快照（返回 `pre_restore_snapshot_id`）；也可用 `tenant backup-all` / `tenant prune-snapshots` 手动批量备份与清理；生产环境未配置 `SNAPSHOT_ENCRYPTION_KEY` 时启动会记录告警日志。
- 大模型成本治理：`LLM_MONTHLY_TOKEN_BUDGET`（默认 `0` 不限制）、`LLM_MONTHLY_COST_BUDGET_USD`（默认 `0.0` 不限制）；有租户上下文时通过 `erik_usage_event` 持久记录租户 UTC 月度 token/成本并优先使用套餐/订阅配额覆盖（跨重启生效、跨进程共享），超限或订阅暂停返回 `LLM_BUDGET_EXCEEDED`。
- 客户端接口域名与平台接口域名：`CLIENT_API_BASE_URL`（客户端/托管 H5/Web 页面调用 API、附件下载链接与 OpenAPI servers 使用的外部域名或路径前缀；留空表示同源相对路径；必须为 http(s) 地址，不允许凭据、查询参数或片段）、`DINGTALK_API_BASE_URL`（默认 `https://api.dingtalk.com`）、`FEISHU_API_BASE_URL`（默认 `https://open.feishu.cn`）、`WECOM_API_BASE_URL`（默认 `https://qyapi.weixin.qq.com`）；`CLIENT_CORS_ORIGINS`（逗号分隔的跨域客户端来源，如 `https://app.example.com`，用于客户端页面与 API 分域部署时启用 CORS，留空不启用；来源仅接受 http(s) 的 scheme://host[:port]，不允许路径）；平台域名可指向沙箱或代理，`PLATFORM_CALLBACK_BASE` 继续用于平台回调地址前缀。
- 数据库连接池：`DB_POOL_SIZE`（默认 `5`）、`DB_MAX_OVERFLOW`（默认 `10`）、`DB_POOL_TIMEOUT`（默认 `30`）、`DB_POOL_RECYCLE`（默认 `1800`）、`DB_POOL_PRE_PING`（默认 `true`），仅对 PostgreSQL 生效，SQLite 保持默认。
- 平台适配配额与巡检上限：`PLATFORM_TENANT_RATE_LIMIT_RPS`/`PLATFORM_TENANT_RATE_LIMIT_BURST`、`PLATFORM_GLOBAL_QUOTA_PER_MINUTE`/`PLATFORM_QUOTA_WINDOW_SECONDS`、`PLATFORM_QUOTA_OVERRIDES`（JSON 覆盖 `*`/平台/`platform:tenant`）、`PLATFORM_MAX_PAGE_SIZE`（默认 `100`）、`PLATFORM_MAX_INSPECT_PAGES`（默认 `20`）；超限返回 `PLATFORM_RATE_LIMITED` 429（带 Retry-After）或 `PLATFORM_PAGE_LIMIT_REACHED`；配置 `REDIS_URL` 时共享熔断状态使用 Redis，否则内存回退。
- 计费与安全运维：Console `/console/billing`、`/console/tasks`、`/console/diagnostics`；平台管理员安全 API `/admin/api/v1/security/impersonation-grants`（创建/启动/撤销，默认 TTL 900s、最大 3600s）与 `/admin/api/v1/security/hosted-tokens/revoke`；Alembic 0007/0008 迁移。
- 企业登录与审计留存：`MFA_CHALLENGE_TTL_SECONDS`（默认 `300`）、`MFA_CHALLENGE_MAX_ATTEMPTS`（默认 `5`）、`MFA_ISSUER`；`SNAPSHOT_RETENTION_DAYS`（默认 `0`）、`AUDIT_ARCHIVE_DIR`、`AUDIT_ARCHIVE_RETENTION_DAYS`（默认 `0`）；租户策略/法务保留见 `GET/PUT /admin/api/v1/tenants/{tenant_id}/retention-policy`，审计链校验与外部归档见 `GET /admin/api/v1/compliance/audit-chain/verify`、`/admin/api/v1/compliance/audit-archives` 与 CLI `audit verify-chain|archive`。
- AI 安全与 SLO：`AI_SAFETY_ENABLED`（默认 `true`）、`AI_SAFETY_STRICTNESS`（`standard|strict`）、`AI_SAFETY_MAX_INPUT_CHARS`（默认 `16000`）、`AI_SAFETY_MAX_OUTPUT_CHARS`（默认 `8000`）；`SLO_ERROR_BUDGET_ENABLED`（默认 `true`）、`SLO_WINDOW_SECONDS`（默认 `2592000`）、`SLO_HTTP_AVAILABILITY_TARGET`（默认 `0.99`）、`SLO_LATENCY_TARGET_MS`（默认 `1000`）、`SLO_LATENCY_RATIO_TARGET`（默认 `0.95`）、`SLO_SCHEDULER_SUCCESS_TARGET`/`SLO_SCHEDULER_DEAD_LETTER_TARGET`/`SLO_NOTIFICATION_DELIVERY_TARGET`/`SLO_BACKUP_SUCCESS_TARGET`、`ALERT_DEDUPE_WINDOW_SECONDS`（默认 `300`）。
- Helm 与蓝绿发布：`deploy/helm/ai-industry-saas/` Chart 与 README；`python scripts/deploy_blue_green.py --dry-run`（健康/指标/冒烟门禁、切换、观察、失败自动回滚、JSON 审计报告）；`python scripts/rotate_secrets.py validate|plan`（只读，不连接集群/不打印密钥）。
- 大模型相关开关：`LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY`（或各供应商环境变量如 `DEEPSEEK_API_KEY`/`DASHSCOPE_API_KEY`/`ZHIPU_API_KEY`/`MOONSHOT_API_KEY`/`ARK_API_KEY`/`OPENAI_API_KEY`/`ANTHROPIC_API_KEY`/`GEMINI_API_KEY`/`AZURE_OPENAI_API_KEY`）、`LLM_TIMEOUT_SECONDS`、`LLM_MAX_RETRIES`、`LLM_API_VERSION`（Azure 默认 `2024-10-21`）、`LLM_CONFIG_KEY`（控制台密钥加密材料，缺省回退 `API_ENCRYPTION_KEY`/`SECRET_KEY`）；管理后台 `/console/llm` 保存的配置优先于以上环境变量。
- 当前已实现 P0-P4 核心、14 个行业包定义、三平台适配器与 HTTP 网关真实巡检（核心/可选分节容错与按需 records）、P7-ADP-06 企业微信模板导入向导、控制面保留期清理、业务关停开关、生产调度 Worker/租约心跳/CLI、平台凭据运行时解析、控制面 DB 备份 CLI/校验、Console 账号安全与用户管理 API/页面、持久调度任务队列（0005）、运行时功能开关覆盖（0006）、通知渠道健康/失败重放与自动化规则管理、控制面 DB 恢复自动化与备份目录、LLM token/成本指标与月度预算保护、审计导出与 PII 脱敏/合规报告、生产配置 fail-fast/非 root 镜像/Redis 鉴权与持久化、JSON 结构化日志/traceparent/请求耗时指标、平台网关熔断、控制面自动备份、K8s 部署清单/迁移守卫/CI 安全扫描/SBOM/发布流水线、一键安装脚本 install.sh（本地/Docker）、托管消息中心/通知偏好/托管审批 API、P8 离线加固、安全加固（入站限流/载荷加密/回调防重放/快照加密/缓存三连防护/CSRF Origin/安全响应头/密钥 fail-closed）与 22 个国内外主流大模型适配及 Console 配置（968 项测试：本地 960 passed + 8 skipped；真实 PostgreSQL 16 集成 8 passed + 1 skipped Redis）；真实平台沙箱、真实 LLM 联调、P6/P7 逐包验收、渗透/实机性能与生产部署培训待后续；运维、备份恢复与升级/切换演练见 [`docs/运维手册.md`](docs/运维手册.md)。已交付 P9 生产化第三批：SaaS 计费订阅与配额、受控 impersonation/托管 token 撤销与 nonce、平台配额/共享熔断/增量巡检游标、Console 任务中心/诊断/基础 i18n/移动端、适配器/通知/备份/调度/错误指标、PostgreSQL 16 连接池与真实集成测试。已交付 P9 生产化第四批：TOTP MFA/恢复码与 `auditor` 只读角色、租户保留策略/法务保留/审计哈希链与外部归档、持久租户 LLM 预算/内容安全与注入防护/Prompt 版本与评测、客户成功生命周期/健康分/支持诊断/双人审批销毁、SLO/错误预算/备份恢复与故障演练/事故 runbook、Helm Chart/蓝绿发布回滚/密钥轮换工具（Alembic 0001→0011 单链）。生产化与商业化后续任务（P9-A/B/C）见 dev 分支 `docs/开发任务规划.md` 第 11 节。

## 项目宠物 · 垒垒（Leilei）

<img src="assets/pet/zh/leilei-onduty.svg" width="150" alt="垒垒（Leilei）值守形态">

**垒垒（Leilei）** 是 ai-industry-saas 的河狸：戴着底座蓝安全帽（六边形徽记），腰带挂着 14 个行业包方块，寓意把通用底座垒稳、把 14 个行业包一块块装上。五种形态跟着平台场景切换，十二种表情跟着你点；在[项目站点](https://package.erik.xyz/ai-industry-saas/)里它担任首屏主角、内页提示、404 页的巡检员，以及「只有宠物、没有文字」的返回顶部按钮。项目单独保存一套宠物图集（`assets/pet/zh/` 与 `assets/pet/en/`），与站点图集分开使用。

| 值守 `(⌐■_■)` | 装包 `(＾▽＾)` | 切换 `(・_・)?` | 巡检 `(⌐■_■)🔍` | 打盹 `(-_-)zZ` |
|---|---|---|---|---|
| <img src="assets/pet/zh/leilei-onduty.svg" width="80" alt="值守"> | <img src="assets/pet/zh/leilei-packs.svg" width="80" alt="装包"> | <img src="assets/pet/zh/leilei-switch.svg" width="80" alt="切换"> | <img src="assets/pet/zh/leilei-agent.svg" width="80" alt="巡检"> | <img src="assets/pet/zh/leilei-dozing.svg" width="80" alt="打盹"> |
| 抱着通用底座模块待命 | 把 14 个行业包方块装上底座 | 双箭头卡片，执行受控切换与升级 | 戴耳麦拿放大镜，查看看板与问答 | 非工作时段安静休息 |

十二种表情（`assets/pet/zh/expressions/*.svg`，英文版在 `assets/pet/en/expressions/`）：笑、欢乐、哭、沮丧、惊恐、愤怒、撒娇、卖萌、讨好、敲打、捂脸、吐舌头，每个 SVG 自带情绪特效与循环动画并遵循 `prefers-reduced-motion`。

## 文档

- [`docs/通用底座-项目规划与功能拆分.md`](docs/通用底座-项目规划与功能拆分.md)：通用底座完整规划（元模型、B1-B20、行业包规范与机制、后台选行业初始化、受控切换与升级、多平台适配、工具网关 S1-S10、验收清单、二期扩展、防呆设计 GP1-GP15）
- `docs/行业包/02-纺织行业包.md`、`03-3C行业包.md`、`04-充电器行业包.md`、`05-照明灯具行业包.md`、`06-家具行业包.md`、`07-设计行业包.md`、`08-五金加工制造行业包.md`、`09-元器件行业包.md`、`10-手工品行业包.md`、`11-玩具制造行业包.md`、`12-包装行业包.md`、`13-医疗器械行业包.md`、`14-服装行业包.md`、`01-模具行业包.md`：14 个行业包完整配置（模具文档列末）
- [`docs/详细功能设计/`](docs/详细功能设计/)：可开发级详细功能设计，共 5 篇：
  - [`00-总体架构与平台适配.md`](docs/详细功能设计/00-总体架构与平台适配.md)：服务架构、控制面/数据面边界、平台适配契约、三平台能力矩阵与兜底策略、字段映射、请求与事件链路
  - [`01-数据模型与运行态存储.md`](docs/详细功能设计/01-数据模型与运行态存储.md)：控制面运行态库表结构、平台数据面表字段约定、平台资源映射、一致性与对账
  - [`02-行业包引擎与选行业切换.md`](docs/详细功能设计/02-行业包引擎与选行业切换.md)：manifest 规范、包注册校验发布、选行业初始化、同包升级、受控切换、覆盖层
  - [`03-流程表单通知审批与工具网关.md`](docs/详细功能设计/03-流程表单通知审批与工具网关.md)：表单与写回闸门、状态机、自动化、通知、审批、工具网关 S1-S10、服务托管页面与 Console API
  - [`04-Agent看板安全测试与7个行业包配置开发.md`](docs/详细功能设计/04-Agent看板安全测试与7个行业包配置开发.md)：Agent 运行时、看板与查询、安全合规、测试验收、7 包配置开发
- [`docs/运维手册.md`](docs/运维手册.md)：部署、监控巡检、备份恢复、升级/切换/回滚演练与故障处置 runbook
- P9 生产化与商业化任务规划（真实平台/调度高可用/可观测性/安全合规/计费配额/LLM 治理/业务闭环/行业包生态）：见 dev 分支 `docs/开发任务规划.md` 第 11 节
- 关联仓库：[`../ai-industry`](../ai-industry)（自建版：Laravel + Filament + Vue3 H5 + PostgreSQL）

## 开源许可

本项目代码与文档以 [Apache-2.0](LICENSE) 许可开源。⁣​‌‌​‌​​​​‌‌‌​‌​​​‌‌‌​‌​​​‌‌‌​​​​​‌‌‌​​‌‌​​‌‌‌​‌​​​‌​‌‌‌‌​​‌​‌‌‌‌​‌‌​​‌​‌​‌‌‌​​‌​​‌‌​‌​​‌​‌‌​‌​‌‌​​‌​‌‌‌​​‌‌‌‌​​​​‌‌‌‌​​‌​‌‌‌‌​‌​⁣

- **代码注释**：核心模块保留中文 docstring 与关键设计/限制说明注释（如 `shortcut:` 标记的已知边界），便于审计、排障与后续扩展。
- **代码混淆**：提供构建期混淆脚本 `scripts/obfuscate_release.py`，在 `dist/obfuscated` 生成去注释/docstring、作用域感知局部变量重命名、仅保留 `.pyc` 字节码的发布包（支持 `--pyarmor` 接入 PyArmor）；源码仓库保持可读、可测试、可审计。
- `app/`、`packs/`、`docs/`、`tests/`、`alembic/` 等仓库内容均遵循 Apache-2.0（除非文件另有说明）。
- 第三方依赖遵循各自许可证。
- 项目宠物「垒垒」图集（`assets/pet/`）为本项目原创绘制，随项目一同开源。
- **商业授权**：商业授权、企业定制与 SLA 支持请联系 **erik@erik.xyz**。

> v2.12.0（2027-01-02）：安全/一致性/运维审计问题集中修复，包含自动化 `create_record` 与 saga 回滚修正、平台回调表引用重建与重试语义、审批提交鉴权与并发决策串行化、记录锁统一拦截与管理员解锁、管理员删除保护、审计补齐、Alembic 0014/0015（账号唯一索引与持久幂等）、Compose/Helm/K8s 默认安装与网络策略修复、监控告警修正、异地备份可观测性、托管表单/控制台交互修复；详见 `docs/实现进度.md` 与版本日志。
>
> v2.11.0（2026-12-28）：安全与可靠性审计加固，包含回调验签 fail-closed、生产配置 fail-fast、Alembic 0012 审计链唯一序号、迁移 Job、PG 客户端/PGPASSWORD、托管表单数据范围、删除保护、配额/恢复令牌原子化与 CI/Release 真实服务测试；详见 `docs/实现进度.md` 与版本日志。
