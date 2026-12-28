# 详细功能设计 04 — Agent、看板、安全测试与 7 个行业包配置开发（多平台版）

> 版本：v1.0 / 2026-12-23
> 依据：`docs/通用底座-项目规划与功能拆分.md` 的 2.9/2.10/2.11、S1-S10、T1-T18、SEC1-SEC19、行业包 G/DB 系列
> 范围：Agent 运行时与 AI 问答、看板与查询、三平台安全合规与运维、测试验收、7 个行业包配置开发。

## 1. Agent 运行时与 AI 问答

### 1.1 Agent 定义与加载

- 定义来自行业包 `agents.yaml`（manifest 安装时登记；运行时服务缓存解析后的定义与提示词/schema 版本，**配置缓存可放运行态**，业务数据仍写平台表）。
- 字段：`code(G1..Gn)`、`name`、`enabled`、`triggers`（schedule/event/qa）、`qa_roles`、`read_entities`（平台表白名单）、`write_tools`（写白名单）、`output_schema`、`prompt_file`、`prompt_version`、`limits`（max_tool_rounds/timeout/max_tokens）。
- 平台职责：平台仅作为消息/机器人入口与数据承载；Agent 推理、工具调用、schema 校验、B13 写回均在服务侧。三平台共用同一 Agent 定义/提示词/schema。

### 1.2 运行流程（`AgentRunner`）

1. **触发**：Scheduler（cron 扫描/每日 08:30 汇总/按行业包配置）、平台事件回调（表单提交/审批完成/交付确认等，经 `/api/v1/platform/{platform}/callback`）、QA 请求（机器人 `/api/v1/bot/{platform}/message` 或 `/qa` 页/`/api/v1/qa/ask`）。
2. **上下文**：按 `read_entities` 通过 `TableAdapter` 读取当前租户平台数据（脱敏敏感字段、限制字段/行数）；拼接系统提示（规则、人工闸门、输出 schema、时区、引用必须来自工具结果的主对象编码/记录 ID）；创建 B13（status=running）。
3. **LLM 调用**：Provider 适配（22 个国内外主流预设：OpenAI/Anthropic Claude/Google Gemini/Azure OpenAI/Mistral/Groq/xAI、DeepSeek/通义千问/智谱 GLM/Kimi/豆包/腾讯混元/文心 ERNIE/MiniMax/讯飞星火/百川/零一万物、OpenRouter/SiliconFlow/Ollama/自定义 OpenAI 兼容），超时 30s、重试≤2（超时/5xx 指数退避）；优先使用 Console `/console/llm` 配置（接口地址、模型、密钥、超时/重试），其次环境变量/应用设置，最后预设默认值；工具循环≤`max_tool_rounds`（QA 最多 8；定时任务默认 3）；记录 token/成本到 B13；预算/频率按租户配置限制。
4. **工具调用**：仅允许定义中的工具；`TableAdapter` 读写平台表；写工具经 WriteGate（白名单字段/人工闸门/权限/状态机/审计）。工具调用参数校验失败/平台错误返回结构化错误给模型（不崩溃）。
5. **输出校验**：JSON Schema 校验；失败自动修复重试最多 2 次（附校验错误）；仍失败 → B13 `status=schema_failed`，跳过写回，告警管理员（Console + 平台消息/邮件）。
6. **写回与报告**：仅执行 `write_tools`（更新 AI 专属字段、创建 B9 通知）；写平台表 + B12（`actor_type=ai_agent`，`source_ref=agent_run_id`）。报告/摘要落 B13.output_json；报告通知按规则写 B9/平台消息；人工反馈写 B13.feedback。
7. **降级/失败**：模型不可用/超时 → 记录失败、告警、不写回；预算超限暂停该租户 Agent 并通知管理员；LLM 输出非法/无引用 → 不写回。

### 1.3 AI 问答

- 权限：仅 `qa_roles`（通常 R1/管理层）；身份由平台通讯录/角色映射校验；非管理层返回拒绝提示并记录（不调用 LLM）。
- 流程：问题 → B13（qa）→ 工具循环（`read_entity`/`query_aggregate`/`search_records`/`get_record_detail`/`get_work_calendar`）→ 答案 + 引用 `[{entity, record_id, main_object_code, platform_link}]`；引用必须来自工具实际读取的记录集合（未读取的剔除/触发重答）；无依据时输出"无相关记录"；敏感字段脱敏后送 LLM；答案渲染白名单（防 XSS/危险链接）。
- 平台交互：机器人收到问题 → 服务处理 → 回复平台消息卡片（含主对象编码与记录链接，链接指向平台表格记录/服务看板）；`/qa` 页同接口。
- 反馈：平台卡片反馈按钮或 `/api/v1/qa/feedback` → B13.feedback（采纳/驳回/修正）；纳入评测集。

### 1.4 大模型 Provider 与 Console 配置（v2.5.0）

- **供应商目录**（`app/v1/agents/provider_catalog.py`，共 22 个预设）：
  - 国际主流：`openai`、`anthropic`、`gemini`（Google OpenAI 兼容端点）、`azure_openai`（`api-key` 头 + `/openai/deployments/{deployment}`，需填资源终结点与部署名）、`mistral`、`groq`、`xai`。
  - 国内主流：`deepseek`、`qwen`（通义千问，阿里云百炼 `compatible-mode/v1`）、`zhipu`（智谱 GLM）、`moonshot`（Kimi）、`doubao`（火山方舟 Ark）、`hunyuan`（腾讯混元）、`ernie`（百度文心千帆 v2）、`minimax`、`spark`（讯飞星火）、`baichuan`、`yi`（零一万物）。
  - 聚合 / 本地 / 自定义：`openrouter`、`siliconflow`、`ollama`（本地，无需 API Key）、`openai_compatible`。
  - 支持别名（如 `claude`→`anthropic`、`kimi`→`moonshot`、`glm`→`zhipu`、`dashscope`→`qwen`、`volcengine`→`doubao`、`wenxin`→`ernie`）。
- **配置优先级**：Console 配置（`llm_config` 表，启用时）> 环境变量 / 应用设置（`LLM_PROVIDER`/`LLM_BASE_URL`/`LLM_MODEL`/`LLM_API_KEY` 或供应商专属环境变量如 `DEEPSEEK_API_KEY`/`DASHSCOPE_API_KEY`/`ZHIPU_API_KEY`/`MOONSHOT_API_KEY`/`ARK_API_KEY`/`OPENAI_API_KEY`/`ANTHROPIC_API_KEY`/`GEMINI_API_KEY`/`AZURE_OPENAI_API_KEY`）> 预设默认地址与模型。
- **管理入口**：
  - Console 页面 `/console/llm`（平台管理员）：选择供应商、填写接口地址 Base URL、模型/部署名、API Key、超时（1..120s）与最大重试（0..2），可启用/停用；展示当前生效配置与来源。
  - 管理 API：`GET/PUT /admin/api/v1/llm-config`、`GET /admin/api/v1/llm-config/providers`（平台管理员，写入记 `llm_config.update` 审计）。
- **密钥安全**：`api_key` 支持 `env:变量名` 引用（仅存引用）或明文提交后以 AES-256-GCM 加密存入 `llm_config.api_key_enc`（密钥材料 `LLM_CONFIG_KEY` 缺省回退 `API_ENCRYPTION_KEY`/`SECRET_KEY`）；接口、页面与审计仅返回 `api_key_configured`/`api_key_masked=********`/`api_key_ref`，不回显明文。表结构由 Alembic `0003_llm_config` 迁移创建。

### 1.5 工具契约

| 工具 | 读/写 | 输入 | 约束 |
|------|-------|------|------|
| read_entity | 读 | entity、fields、filters、order、limit≤200 | 平台表白名单；数据范围/字段脱敏 |
| query_aggregate | 读 | 看板查询 DSL（entity/group_by/aggregates/filters/time） | 仅白名单字段；参数化；≤1000 行 |
| search_records | 读 | q、entity、limit | 主对象编码/名称/单号 |
| get_record_detail | 读 | entity、id | 详情+关联摘要（脱敏） |
| get_work_calendar | 读 | 起止日期 | B15 平台表 |
| update_ai_summary | 写 | entity、id、field(AI 专属)、summary | 只写 AI 字段；仅白名单实体 |
| update_ai_impact_summary | 写 | 同上（变更类） | 同上 |
| create_outbox_notification | 写 | rule_node、recipients、template_code、vars、object_ref | 仅写 B9 通知，走模板/规则校验；不直接外发 |

- 禁止：SQL、审批/决策/关闭/责任判定写入、修改状态/数量/日期/人工字段、越权读取。
- 日志：每次工具调用记审计摘要（B12/B13），读敏感字段也记录。

### 1.6 业务关停开关与保留期治理（v2.6.0）

- **业务关停开关**：`app/feature_switches.py` 注册 9 项环境开关（默认开启）：表单与附件、看板、AI 问答/Agent、平台回调、初始导入、合规备份恢复、行业包生命周期写操作、企业微信模板向导、通知外发。HTTP 中间件按路径与方法匹配返回 `503 FEATURE_DISABLED`（API JSON / 页面 HTML），`/healthz` 输出 `features` 状态；AI 运行时与通知外发在服务层再做一次守卫，通知关闭时保留 pending 发件箱记录。
- **保留期清理**：`app/v1/retention.py` 清理过期会话、超期审计日志和无告警终态任务；任务以 `coalesce(last_run_at, updated_at, created_at)` 判断活跃时间，分批删除并重复筛选谓词，单类异常隔离；维护循环在备份或保留期任一启用时启动，备份失败不阻断清理。
- **真实巡检**：钉钉/飞书/企业微信 HTTP 网关 `inspect_assets` 分页巡检并把平台错误向上抛出，健康/漂移报 `ADAPTER_INSPECTION_FAILED` 而非 `ASSET_MISSING_ON_PLATFORM`；字段匹配优先 `field_id`；仅模板接管的租户同样进入巡检。

### 1.7 生产调度、巡检韧性与安全加固（v2.6.1）

- **调度 Worker**：`scheduler_runner` 暴露 `run_scheduler_cycle`/`auto_scheduler_loop`/`get_scheduler_status`，按 active binding 租户执行通知发送、自动化扫描、审批超时与漂移巡检；单租户失败隔离；`JobRunState` 全局锁 `scheduler:global` 与维护锁 `maintenance:global` 保证多实例去重；`/healthz` 输出真实调度状态与循环计数，`/metrics` 增加 `aiis_scheduler_running`/`aiis_scheduler_loops_total`/`aiis_feature_enabled`；新增 `scheduler_enabled`/`scheduler_interval_seconds`/`scheduler_lock_ttl_seconds` 配置。
- **巡检容错与 records 按需**：HTTP 网关核心分节严格失败（`ADAPTER_INSPECTION_FAILED`），可选分节失败写入 `snapshot.errors`；Drift/health 跳过受影响分节的缺失推断并报 `ADAPTER_INSPECTION_PARTIAL`；`inspect_assets(ctx, include_records=False, *, record_table_keys=None)` 默认不拉 records，对账只拉 outbox。
- **安全加固**：Console/Admin API CSRF Origin/Referer 校验（403 `CSRF_FAILED`）、统一安全响应头（生产 HSTS）、`env:` 之外密钥引用 fail-closed、`/metrics` 功能开关指标；对应测试 `tests/test_scheduler_runner.py` 与 `tests/test_production_hardening.py`。
- **P9 规划**：生产化/商业化/生态任务详见 dev 分支 `docs/开发任务规划.md` 第 11 节。

### 1.8 凭据运行时、账号安全与托管闭环（v2.6.2）

- **调度与锁**：scheduler/maintenance 全局锁增加租约 heartbeat，新增 CLI `scheduler run`/`scheduler status`，调度延迟/错误可观测，剩余队列化/死信/任务历史见 P9-OPS-04。
- **凭据运行时与 DB 备份**：`platform_credentials.py` 从 `erik_platform_credential` 解析 active 凭据（tenant 覆盖 global；`env:` 解析；其余前缀 fail-closed）并在非 memory 模式构造平台 HTTP adapter；`db_backup.py` + CLI `db backup` 支持 SQLite 在线备份 / PostgreSQL `pg_dump`（自动备份/PITR/对象存储仍属 P9-OPS-02）。
- **Console 账号与用户管理**：自助改密、会话列表/注销其他会话、平台管理员 console-users 列表/创建/更新/软停用/重置；密码强度、最后管理员与自停用保护、审计；HTML 页面/SSO/MFA 仍属 P9-SEC-02/P9-CON-02。
- **托管消息与审批**：消息中心页、通知列表/已读、通知偏好、托管审批查询/动作 API；租户/角色/参与人校验与幂等键；消息相关路径纳入 forms 开关。
- **测试与规划**：新增 `test_scheduler_ops.py`、`test_platform_credentials_runtime.py`、`test_db_backup.py`、`test_console_account_security.py`、`test_hosted_messages.py`、`test_hosted_approvals.py`；全量 **709 passed**；P9 任务规划新增 P9-OPS-04 / P9-SEC-04 / P9-CON-02 并标注已交付/剩余状态。

### 1.9 生产基线加固与质量门禁（v2.6.3）

- **生产配置与部署**：`APP_ENV=production` 启动 fail-fast 校验（强 `SECRET_KEY`、非默认管理员密码、启用自动备份时的 `SNAPSHOT_ENCRYPTION_KEY`、启用载荷加密时的 `API_ENCRYPTION_KEY`）；Dockerfile 非 root 用户与只读目录权限、`.dockerignore`、compose 必填密钥/Redis 鉴权与 AOF；`/healthz` 暴露应用版本与核心版本。
- **可观测性与韧性**：`app/observability.py` JSON 日志与请求耗时日志/指标；三平台 HTTP 网关接入 `AsyncCircuitBreaker`（熔断打开返回 `PLATFORM_CIRCUIT_OPEN`/503），保留令牌桶与指数退避重试。
- **备份与校验**：`backup_control_plane` 在维护锁内自动备份控制面库并按保留期清理；`db verify --input` 支持 SQLite `integrity_check` 与 PostgreSQL `pg_restore --list`；租户备份/控制面备份/保留期清理失败互相隔离。
- **CI 与缺陷修复**：quality（compileall/ruff/pip check）、test（PostgreSQL 16 + Redis 7 + 覆盖率门禁 80%）、docker 构建冒烟；修复 `console_admin` 未导入 `IntegrityError`（并发用户名冲突会抛 NameError 而非 409）及 `test_write_gate` 恒真断言；新增 `test_p9_baseline.py`、`test_integration_services.py`，全量 **721 passed**；P9 任务规划新增 P9-ARCH-01/P9-OPS-05/P9-QA-02 并更新 Gate M9-PROD。

### 1.10 P9 生产化第一批交付与测试基线（v2.7.0）

- **调度队列**：`erik_scheduler_task` + Alembic 0005、去重入队、租户并发、租约/心跳、超时隔离、指数退避重试、死信 alert、历史/重跑 CLI/API、终态清理；测试 `tests/test_scheduler_queue.py`、`tests/test_scheduler_task_retention.py`。
- **Console 与合规**：`/console/account`、`/console/users` 页面；审计导出 JSON/CSV + PII 脱敏 + SHA-256 + 导出审计、合规报告、字段分级；测试 `tests/test_console_account_pages.py`、`tests/test_compliance_audit.py`、`tests/test_tenant_isolation_hosted.py`。
- **可观测性与部署**：`app/metrics.py`、traceparent/X-Trace-ID、`deploy/monitoring/` 告警/Grafana；`deploy/k8s/` 安全清单、`scripts/migration_guard.py`；CI Bandit/pip-audit/Trivy/CycloneDX SBOM 与 `release.yml`；`cryptography==51.0.1`；测试 `tests/test_observability_baseline.py`、`tests/test_deploy_manifests.py`、`tests/test_migration_guard.py`。
- **验收结果**：全量测试 **780 passed, 2 skipped**（本地；PostgreSQL/Redis 集成测试在 CI 运行），覆盖率 **84.72%**（80% 门禁通过）；隐藏水印与 ruff 通过；迁移链 0001→0005 单链单 head。

### 1.11 P9 生产化第二批与一键安装（v2.8.0）

- **运行时开关（P9-CON-01/02）**：`erik_runtime_feature_switch` + Alembic 0006；API `GET/PUT/DELETE /admin/api/v1/feature-switches`、Console `/console/switches`、审计 `feature_switch.update`/`feature_switch.reset`；`/healthz.features`、`/metrics aiis_feature_enabled`、中间件 503 与服务守卫无需重启生效（2s 缓存 TTL）。
- **运营闭环（P9-APP-01）**：Console `/console/channels`（渠道健康、失败 outbox、单条/批量重放）与 `/console/automations`（规则列表/启停）；API `/admin/api/v1/tenants/{id}/notification-channels/health`、`/notification-outbox*`、`/automations*`；自动化禁用后 `scan_due`/`handle_event` 跳过；租户隔离、角色校验与审计。
- **恢复自动化（P9-OPS-02）**：`list_backups`、`restore_database`、CLI `db backups`/`db restore`；SQLite 原子恢复/完整性校验，PostgreSQL `pg_restore` + `PGPASSWORD`、覆盖保护与稳定错误。
- **LLM 成本可观测性（P9-OBS-01/P9-AI-02）**：`app/llm_usage.py`、`/metrics` LLM token/cost/monthly/budget 指标、`LLM_MONTHLY_TOKEN_BUDGET`/`LLM_MONTHLY_COST_BUDGET_USD` 与 `LLM_BUDGET_EXCEEDED`、告警与 Grafana 面板；进程级内存限制已注明。
- **一键安装与 CI 手动触发**：根目录 `install.sh` 支持本地（uv/Python 3.12 + SQLite）与 `--docker`（PostgreSQL 16 + Redis）一键安装，自动生成安全 `.env`、校验迁移并启动/等待 `/healthz`；`ci.yml`/`release.yml` 改为仅 `workflow_dispatch` 手动触发；全量 **820 passed, 2 skipped**（本地；CI PG/Redis 822 passed），覆盖率 **84.92%**。

### 1.12 P9 生产化第三批：计费、安全、Console、平台韧性、可观测性与 PostgreSQL（v2.9.0）

- **计费与配额（P9-BILL-01）**：Alembic 0007；套餐/订阅/幂等用量/月度聚合/配额检查 `QUOTA_EXCEEDED` 429/JSON·CSV 导出（SHA-256）/审计/Console `/console/billing`；未订阅存量租户 fail-open，配额 check-then-insert。
- **多租户安全（P9-ARCH-01）**：Alembic 0008；受控 impersonation（TTL ≤3600s、原因必填、禁止平台管理员目标、撤销/停止立即生效、全程审计）、托管 token `jti` 撤销、表单 nonce 重放防护、`tenant.access_denied` 跨租户拒绝审计与多路径 IDOR 回归矩阵；DB 级 RLS 方案评估待后续。
- **平台适配韧性（P9-ADP-02）**：按租户/平台配额与共享熔断、Redis/内存回退、`JobRunState` 增量巡检游标、分页/页数上限与 `PLATFORM_PAGE_LIMIT_REACHED`；records 保持按需。
- **Console 运营（P9-CON-01）**：`/console/tasks` 告警/任务中心、`/console/diagnostics` 诊断、基础中英 i18n、移动端响应式、失败 outbox 勾选重放；旧页面正文英文翻译与告警确认/静默/升级流待后续。
- **可观测性（P9-OBS-01）**：适配器/通知/备份/调度/错误指标、结构化脱敏错误日志、告警规则与 25 面板 Grafana；指标为进程内计数，OTel 导出与跨 worker 聚合待后续。
- **PostgreSQL 16（P9-DATA-01）**：`DB_POOL_*` 连接池参数；真实 PostgreSQL 16 集成测试（Alembic 升降级、并发锁/租约、JSON/时区、retention SQL、QueuePool）；测试基线 **874 项**（本地 867 passed + 7 skipped；PostgreSQL 16 定向集成 8 passed + 1 skipped Redis），Alembic 链 `0001→0008`，`migration_guard`/隐藏标记/compileall 通过。

### 1.13 P9 生产化第四批：MFA、合规链、AI 治理、客户成功、SLO 与 Helm 发布（v2.10.0）

- **企业登录与审计员只读（P9-SEC-02）**：Alembic 0009；标准库 RFC 6238 TOTP（±1 步窗口、防重放）、一次性恢复码（哈希存储）、登录短时挑战、Console 账号 MFA 绑定/重绑/禁用/恢复码、管理员 MFA 重置（撤销会话、审计）；`auditor` 审计员只读角色（只读页面/GET API、合规报告/导出，写操作拒绝）；OIDC SSO 未实现。
- **租户保留、法务保留与审计链（P9-SEC-04）**：Alembic 0010；租户策略覆盖全局保留天数、dry-run、法务保留（原因/操作人/审批号/到期时间）；清理遵守策略与 legal hold 并持久化运行结果；审计写入按租户追加 SHA-256 哈希链（探测篡改/缺行/重复序号）、不可覆盖外部归档 + manifest、合规报告扩展。
- **LLM 治理与安全防护（P9-AI-02）**：Alembic 0011；`erik_usage_event` 持久租户 UTC 月度 token/成本预算（全局/套餐/订阅覆盖、暂停订阅、`LLM_BUDGET_EXCEEDED`、跨重启生效）；内容安全与间接提示词注入防护（标准/严格模式、长度限制、密钥脱敏、系统提示泄露与工具载荷拦截、审计）接入 AgentRunner/QA；Prompt 版本创建/发布/回滚、评测集/运行与反馈聚合。
- **客户成功与生命周期（P9-CS-01）**：trial/active/grace/suspended/terminated 状态矩阵与租户/订阅同步、懒到期/宽限、非法迁移 409；终止后双人审批数据销毁（前置备份、删除证明、可校验摘要）；6 因子可解释健康分与分节降级支持诊断；Console `/console/customer-success`、`/console/help` 与租户详情诊断入口。
- **SLO、演练与 runbook（P9-OPS-03）**：HTTP/调度/通知/备份 SLI、错误预算与 burn-rate、`/metrics aiis_slo_*`、`GET /admin/api/v1/ops/slo`、CLI `slo report` 与告警去重；`db drill`/`drill fault` 隔离演练与 RPO/RTO JSON；监控资产 +10 告警与 26–29 面板；7 份 `docs/runbooks/`。
- **Helm 与蓝绿发布（P9-OPS-05 / P9-QA-01）**：`deploy/helm/ai-industry-saas/` 生产 Chart 与 `values.schema.json`；`scripts/deploy_blue_green.py` 健康/指标/冒烟门禁、流量切换、观察与失败自动回滚、JSON 审计报告；`scripts/rotate_secrets.py` 只读 validate/plan；测试基线 **968 项**（本地 960 passed + 8 skipped；真实 PostgreSQL 16 定向集成 8 passed + 1 skipped Redis），Alembic 链 `0001→0011`，`migration_guard`/隐藏标记/compileall 通过。

## 2. 看板与查询服务

- 行业包 `dashboards.yaml` 定义（同自建版 DSL：widgets/type/query group_by/aggregates/filters/order/limit/drilldown）。
- 数据来源：平台表。三平台优先使用平台原生看板/仪表盘（由适配器创建，数据绑定平台表）；能力不足时使用服务只读看板页（`GET /dashboard/{tenant}/{code}` 与 `/api/v1/dashboards/{code}/data`）：服务通过 TableAdapter 只读拉取平台数据聚合（不建核心业务库），缓存 60s（按租户+用户范围+参数哈希），数据范围/字段裁剪与平台角色一致。
- 指标一致性：同一 manifest 定义在三平台展示一致；每日巡检核对平台看板与查询定义（漂移告警）。
- 钻取：widget 声明 drilldown 路由到平台表格视图/服务列表页（按能力）。
- 性能：只读聚合分页/字段裁剪；大表使用过滤后计数/聚合，避免全量；平台 API 配额池限流。

## 3. 安全与合规（多平台实现）

| 安全域 | 实现 |
|--------|------|
| 凭据与密钥（SEC1） | 平台 app secret/token、LLM/通知密钥存 KMS/Secret Manager；`platform_credential` 只存引用；按租户/平台隔离；最小 scope；定期轮换；不进代码/日志/提示词 |
| 入口与回调（SEC2） | 仅 HTTPS；平台回调验签（按平台签名规范）、时间戳+nonce 防重放、事件 ID 幂等；Console 登录限流/锁定/MFA 预留；管理 API CSRF/会话安全；IP 限流 |
| 租户隔离（SEC3） | **运行态**：tenant_id 贯穿所有查询/缓存/日志/任务；**平台侧**：每租户独立平台企业/空间/表命名空间；适配器凭据按租户；跨租户访问测试 + 审计；运营管理员最小权限并审计 |
| Agent 安全（SEC4） | 工具白名单、无 SQL、schema 校验、人工闸门、禁止自批、QA 限管理层、轮数/超时/成本上限、B13 审计；记录/附件/OCR 不可信隔离 |
| LLM 数据合规（SEC5） | 送 LLM 字段最小化/脱敏；合规区域/不用于训练模型 + DPA；PIPL/数据出境评估；日志脱敏与留存期 |
| 附件与图纸（SEC6/SEC10/SEC11） | 平台云盘/文档权限为第一层；服务附件元数据敏感性分级/下载鉴权审计/水印；图纸/3D/2D 链接禁止公开外链、有效期与撤销；导出/打印审计；平台权限不足时服务代理/只读页兜底 |
| 审计完整性（SEC7） | B12 平台表仅追加（平台权限禁改删；服务账号/自动化无权改删）；敏感查询/下载/导出/打印也记录；定期归档导出；平台权限不足无法禁改删的平台登记风险并由服务侧镜像审计（运行态 append-only 审计副本可选） |
| 账号权限（SEC8/SEC15） | 平台管理员 MFA/SSO、离职回收经身份适配器同步；服务账号与人工账号分离；权限/规则/行业包变更审计；异常操作告警（批量导出/非工作时间审批/规则权限变更/Agent 写回激增）；关键操作双人复核 |
| 间接提示词注入（SEC12） | 记录/附件/OCR 文本不可信隔离；输出白名单渲染防 XSS/危险链接；工具参数校验/调用上限；红队测试 |
| 备份与恢复（SEC13/T8） | 运行态 DB `pg_dump`；平台业务数据定期 API 导出（表格 JSON/CSV + 附件/云盘链接清单）存对象存储加密；配置/提示词 Git 备份；恢复演练；退租删除与证明 |
| 留存销毁/数据主体（SEC14/B16） | 留存期限 B14/平台配置；F23/B16 平台表；到期清理待办+审批+双人复核+删除证明；员工数据访问/更正/删除流程 |
| 供应链/行业包（SEC16/IP12） | 平台/LLM 供应商安全评估（SLA/DPA/区域/零留存）；行业包签名/评审/受审迁移；平台应用审核/上架/scope 评审；事件响应预案与演练 |
| CI/CD（SEC17） | SAST/DAST、依赖/密钥扫描、镜像扫描门禁；安全发布检查单 |
| 隐私组织（SEC18） | DPIA、隐私告知模板、DPO 联系人、供应商 DPA/审计权清单 |
| 客户端/会话（SEC19） | 服务托管 H5/Web：令牌存储、会话超时/单点登出、水印、PWA 缓存清理；平台内入口沿用平台安全能力并补充服务校验 |

**多平台特有风险控制**：

- 平台表直改绕过服务校验：写权限收紧至管理员/服务账号（能力允许）；表单入口尽可能是原生但需能满足校验，否则服务托管表单；每日对账发现服务外变更（对比 updated_at/B12）并告警。
- 平台无跨表事务：幂等键+补偿+每日对账（T1）；关键链路中间态 + 重试 + 人工修复。
- 平台 API 限流/配额：令牌桶预算+批量队列+退避+降级 1 分钟同步（J8 策略）；配额告警；平台故障降级预案（只读服务页/暂停自动写回/通知升级）。
- 平台配置漂移：基线快照（`pack_installed_asset` checksum）+ 每日巡检 diff 告警；变更走 Console/服务，平台侧直接修改变更需审计。
- 多租户凭据：每平台/每租户独立凭据与适配器配置，加密存储；日志脱敏；轮换提示。

## 4. 测试策略与验收用例

### 4.1 测试层

| 层 | 内容 | 方式 |
|----|------|------|
| 单元测试 | Guard/状态机/字段映射/模板渲染/路由/查询 DSL/schema 校验/manifest 校验 | pytest |
| 适配器契约测试 | 三平台各跑同一套 `TableAdapter/ViewFormAdapter/MessageAdapter/ApprovalAdapter/IdentityAdapter/AutomationAdapter/DashboardAdapter/PackInstallerAdapter` 契约 | pytest + 平台沙箱租户 |
| 集成/回调测试 | 验签/防重放/事件路由/幂等/写回补偿/通知重试/审批回调/卡片动作 | 测试平台回调模拟 + 沙箱 |
| 引擎测试 | 预览/安装/升级/切换/回滚/覆盖层/健康检查（含平台能力兜底） | 多平台沙箱 + mock 故障注入 |
| 平台 E2E | 三平台各自真实表单/卡片/审批/看板/机器人入口回归 | 每平台沙箱租户 + 验收脚本 |
| LLM 回归/安全 | prompt 回归集、红队（注入/越权/幻觉）、schema 失败重试、引用校验 | pytest + 评测集 |
| 性能/配额 | 并发回调、批量写回、限流退避、扫描延迟、平台配额池 | k6/脚本 + 监控 |
| 安全测试 | 越权/租户隔离/提示词注入/文件与链接/回调验签/审计完整性/渗透测试配合 | 自动化 + 第三方渗透 |

### 4.2 关键验收用例

| 编号 | 用例 | 期望 |
|------|------|------|
| MP-ACC-01 | 三平台选行业初始化 | 每平台任一行业包预览→安装→自检→激活；平台资源/映射/兜底项正确；失败回滚无残留 |
| MP-ACC-02 | 平台能力兜底 | 企业微信/受限能力按矩阵走服务 Scheduler/托管表单/只读看板；触发不重复不丢失 |
| MP-ACC-03 | 订阅/回调安全 | 伪造签名/重放/重复事件被拒或幂等；平台事件 ID 去重 |
| MP-ACC-04 | 写回校验闸门 | 经服务/托管表单/卡片/自动化/Agent 的所有写路径均受状态机/权限/字段校验；非法拒绝并审计 |
| MP-ACC-05 | 平台直改检测 | 在平台侧直接改关键表/配置被对账/漂移巡检发现并告警 |
| MP-ACC-06 | 幂等/补偿/对账 | 重复触发不重复建单/通知；写回失败补偿重试；每日对账报告准确 |
| MP-ACC-07 | 通知闭环 | 三平台消息卡片/应用消息发送、重试、降级、回执/已读、静默/必达、升级、08:30 汇总 |
| MP-ACC-08 | 审批闭环 | 平台审批创建/回调（或服务兜底审批页）；自批拦截/转交/撤回/超时升级；B11 完整 |
| MP-ACC-09 | Agent/QA | 写白名单/schema 失败跳过告警/引用来自工具结果/非管理层拒绝/反馈写 B13 |
| MP-ACC-10 | 看板 | 平台原生或服务只读页指标一致；数据范围/字段裁剪；缓存不串租户 |
| MP-ACC-11 | 升级/切换/归档 | 同包升级与跨包切换全流程（三平台各至少 1 组），失败回滚；归档只读与留存清理审批 |
| MP-ACC-12 | 覆盖层 | 允许项审批生效；禁止项拒绝；升级后兼容项保留 |
| MP-ACC-13 | 租户隔离/越权 | 跨租户数据/凭据/缓存/日志无泄漏；越权拒绝并审计 |
| MP-ACC-14 | 备份恢复 | 运行态 DB + 平台导出恢复演练一致（抽样核对） |
| MP-ACC-15 | 审计完整性 | 人工/自动化/Agent/服务写回与敏感操作均可追溯，含请求 ID/平台/包版本/拒绝记录 |

### 4.3 NFR 验证

可用性 ≥99.5%；RPO ≤24h、RTO ≤4h；通知送达 ≤5 分钟；扫描周期 10 分钟、超期提醒误差 ≤1 个周期；LLM 单次超时 30s、重试 ≤2；安装/切换预览 ≤60s（常规规模）；平台回调处理 P95 < 1s（ack）；写回 P95 < 1.5s（不含平台限流退避）；三平台各自验收清单 7.1-7.15 通过。

## 5. 7 个行业包配置开发（多平台版）

### 5.1 转换方式

- 行业包文档 `docs/行业包/0X-*.md` 为业务定义单一来源；产出 `packs/<PACK_ID>/` 全部文件（与自建版共用同一业务定义，manifest 增加 `platforms` 能力声明）。
- 每包在三个平台分别生成/校验：
  - **包定义配置（一次编写，三平台共用）**：manifest/entities/states/roles/forms/automations/agents/dashboards/dictionaries/coding/poka_yoke、tests（~8-12 人天/包，与自建版共享可复用产物）。
  - **平台落地配置（每平台）**：`PackInstallerAdapter` 自动创建平台表/字段/视图/表单/角色/通知模板/自动化/看板；对无法程序化创建的平台走模板导入/Console 引导；平台能力兜底配置（服务 Scheduler 规则、服务托管表单、只读看板页）；三平台各进行一次安装自检 + 真实业务对象 E2E 验收。
- 平台侧兜底项登记：每包 × 每平台输出能力矩阵落地清单（原生/变通/兜底）与验收记录。

### 5.2 各包配置规模与平台配置重点

| 包 | 主对象 | D 表 | 角色 | 表单 | 自动化 | Agent | 看板 | 防呆 | 平台配置/兜底重点 |
|----|--------|------|------|------|--------|-------|------|------|-------------------|
| 纺织 TEXT | 布号 | D1-D31 | R1-R16 | F1-F32 | A1-A24 | G1-G8 | DB1-DB9 | PY1-PY24 | 缸号/卷号追溯字段与关联；多轮打样卡片；验布四分制数值校验；染整配方敏感字段权限；免印染分支状态 |
| 3C CONS | 工单号 | D1-D35 | R1-R17 | F1-F30 | A1-A26 | G1-G9 | DB1-DB10 | PY1-PY28 | BOM 版本/ECN 关联；SN 过站与追溯；IQC 抽检计算；平台关联字段能力差异兜底（编码+服务校验）；出货核对 |
| 充电器 CHGR | 批次号 | D1-D32 | R1-R18 | F1-F32 | A1-A27 | G1-G9 | DB1-DB11 | PY1-PY26 | 安规测试记录与设备校准校验（服务兜底）；老化房容量并发；批次正反向追溯；认证有效期与出货放行；召回流程 |
| 照明灯具 LIGHT | 订单号 | D1-D29 | R1-R17 | F1-F30 | A1-A26 | G1-G9 | DB1-DB10 | PY1-PY28 | LED BIN 分档校验；积分球/光电测试表单；老化时长计算；工程安装验收；外协返工 |
| 家具 FURN | 订单号 | D1-D31 | R1-R18 | F1-F32 | A1-A27 | G1-G9 | DB1-DB11 | PY1-PY28 | 拆单板件尺寸链校验（服务）、板材利用率/余料计算、多工序报工、安装验收、外协 |
| 设计 DSGN | 项目号 | D1-D26 | R1-R14 | F1-F29 | A1-A25 | G1-G9 | DB1-DB10 | PY1-PY26 | 合同/回款节点、评审与修改轮次超限、范围变更审批、源文件版本/云盘交付、外包验收、客户外部确认页 |
| 模具 MOLD | 模号 | D1-D25 | R1-R14 | F1-F26 | A1-A22 | G1-G8 | DB1-DB9 | PY1-PY24 | 钉钉参考完整实现；三平台复刻字段/视图/权限；定料单附件强校验→托管表单兜底；外发/排程卡片回调；3D/2D 云盘链接 |

### 5.3 平台配置顺序与验收

- **第一批 P2**：MOLD 在钉钉完整落地（参考实现）；飞书/企业微信在 P6/P7 适配阶段复刻。
- **第二批 P5**：其余 6 包业务定义与平台落地方案并行配置（每包 1 PACK + 0.5 BE 支持）；首平台（钉钉）先完成安装自检与验收。
- **第三批 P6/P7**：飞书、企业微信逐平台安装 7 包（适配器自动创建 + 受限平台模板导入/兜底配置）+ 每平台至少 1 个行业包完整 E2E，其余包执行安装自检与关键路径冒烟。
- **每包交付物**：packs 目录+发布记录、三平台安装预览/自检报告、每平台能力兜底清单、文档一致性核对表、首平台真实业务对象 E2E 验收记录、飞书/企业微信关键路径验收记录。
- **验收清单（每包）**：`pack:validate` 通过；发布 checksum 固定；三平台预览兼容；首平台安装自检通过并逐项验收文档第 11 节；平台原生/兜底项逐条登记并验证；权限/越权、自动化不双触发、通知降级、Agent/看板、防呆逐项通过；文档一致性签字。

### 1.14 安全与可靠性审计加固与测试门禁（v2.11.0）

- **认证/授权**：MFA 关闭/重绑/恢复码需当前密码 + MFA 因子，TOTP 步骤更新/挑战/恢复码使用条件 UPDATE 原子占用；登录支持 `tenant_code` 消歧，重复用户名失败不再联动锁定所有同名账号；退出同时注销 impersonation；LLM 配置自定义 `base_url` 不再继承环境变量 API Key，并拒绝内网/链路本地/凭据 URL。
- **自动化/工具**：调度与回调动自动化的写操作必须通过 WriteGate/状态机（`DefinitionRecordService`）；自动化去重键含租户 ID；`query_aggregate` 超过扫描上限显式报 422；写校验规则支持字面量右值并报告未知左字段。
- **测试与 CI**：CI（push/PR）与 Release verify 启动 PostgreSQL/Redis 服务并安装 Helm，运行 `pytest -q -rs`；新增/更新回归覆盖回调 fail-closed、生产配置 fail-fast、托管表单范围、删除字段限定、备份错误表、MFA 双因子、审计链迁移 0012、配额/恢复令牌、静态站点与部署清单。
