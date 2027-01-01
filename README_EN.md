[中文](README.md) | [English](README_EN.md)

# Universal Collaborative Management AI Agent Workflow — Universal Base + Industry Packs (Multi-platform)

> Same architecture on DingTalk / WeCom / Feishu; pick an industry in the admin console and it applies that industry's tables, flows, roles, forms, automations, Agents and dashboards
>
> Project site: <https://package.erik.xyz/ai-industry-saas/> (Chinese & English · project pet · search · image zoom)

## Introduction

This project is a **collaborative management solution with a runnable service implementation (v2.12.0)** for multiple industries, including the blueprint and development-grade detailed design, plus the FastAPI service, 14 industry pack definitions, mainstream international/Chinese LLM providers and DingTalk / Feishu / WeCom adapters, built on a **Universal Base + Industry Packs** architecture:

- **Universal Base**: tenants and organizations, roles and permissions, audit, notifications, approvals, Agent tool gateway and runtime, pack engine, universal tables B1-B20, admin Console, plus **admin industry onboarding** and **controlled industry switch/upgrade**.
- **Industry Packs**: declaratively define the industry's main object, tables, state machine flows, roles, forms, automations, Agents, dashboards, dictionaries/coding and poka-yoke rules. A tenant chooses an industry once during onboarding; the system previews, validates and applies it automatically. Later industry switches or pack upgrades follow controlled flows (freeze → snapshot/archive → install → verify → activate → audit).
- **Control plane and data plane**: the control plane (tenants, pack registry/bindings/operation records, job idempotency, tenant overrides, platform asset mapping, platform credentials, etc.) lives in the service runtime DB (PostgreSQL 16; SQLite for single-host/development); the data plane (business data) lives in platform AI tables (universal B tables + pack D tables).
- **Platform principle**: "platform AI tables are the business system" (DingTalk AI Tables/Bitable, WeCom smart sheets, Feishu Bitable); no traditional business software backend and no separate core business database. The service handles the AI Agent tool gateway, pack engine, control-plane runtime and admin Console; capabilities missing or restricted on a platform fall back to scheduled scans, API write-back and service-hosted forms/read-only dashboards/Q&A pages/message center.
- **Entry points**: frontline staff use platform cards/forms/scan/photo (or hosted H5/Web forms when native capabilities are restricted); management uses views/dashboards and AI Q&A; AI Agents inspect, remind, summarize, answer questions and give advice in the background.
- **Human fallback**: AI only identifies, advises, reminds and summarizes; decisions requiring human confirmation in each pack (change approval, make/outsource decisions, project closure, responsibility rulings, etc.) must be confirmed by people; Agents never bypass permissions or approvals, and every write-back is logged as "Source: AI Agent" and enters the operation log.

## Architecture

```
Admin Console (tenants / industry onboarding / packs & upgrade/switch / overrides / audit / health / capability matrix)
        │ HTTPS
Universal Base (platform-agnostic, single source)
  ├─ B1-B20 universal tables (tenants/users/roles/pack registry & binding/attachments/notifications/approvals/audit/Agent runs/system params & coding/work calendar/data requests/partner master/dictionaries/overrides, etc.)
  ├─ Meta-model: main object / tables & fields / state machine / roles & permissions / form actions / automations / Agents / dashboards & Q&A / dictionaries, coding, poka-yoke
  ├─ Pack engine IP1-IP12 + admin onboarding INIT1-INIT9 + controlled switch/upgrade SW1-SW10
  └─ Tool gateway S1-S10 / notification & approval framework / dashboard & AI Q&A framework / technical baseline T1-T18 / security & compliance SEC1-SEC19
        │ Loads industry packs (manifest / version / checksum / signature)
Industry Packs (plug-in, 14 initial packs)
  ├─ 01 Textile TEXT   ├─ 02 3C CONS        ├─ 03 Charger CHGR
  ├─ 04 Lighting LIGHT ├─ 05 Furniture FURN ├─ 06 Design DSGN
  ├─ 07 Hardware Mfg HW ├─ 08 Components COMP ├─ 09 Handicraft CRAFT ├─ 10 Toy Mfg TOY
  ├─ 11 Packaging PKG  ├─ 12 Medical DEV MED ├─ 13 Garment GARM  └─ 14 Mold MOLD
  └─ Each pack: entity dictionary D / state machine / roles R / forms F / automations A / Agents G / dashboards DB / poka-yoke PY
        │ Same adapter contract S9
Platform Adapter Layer
  ├─ Table adapter / View-form adapter / Message adapter / Approval adapter / Identity adapter / Automation adapter / Dashboard adapter / Pack installer adapter
        │
   DingTalk  │   WeCom   │   Feishu
        │ Data plane: platform AI tables (universal B tables + pack D tables)
   Control plane: service runtime DB (PostgreSQL 16 / single-host SQLite; B1/B4/B5/B6/B18/B20, etc.)
```

**Tech stack**: Python 3.12 monolith (FastAPI + httpx + pydantic v2 + SQLAlchemy/Alembic + APScheduler/system cron); admin Console uses Jinja2 + HTMX hosted by the service; business data (data plane) lives in platform AI tables, and the service keeps only the control-plane runtime DB (PostgreSQL 16, SQLite for single-host/development); runtime DB physical tables use the `erik_` prefix (e.g. `erik_tenants`, `erik_pack_snapshot`, `erik_llm_config`) via Alembic 0004. Modules are split by "universal base / industry pack definitions / platform adapters (DingTalk, WeCom, Feishu) / LLM / scheduler", so modules can later be replaced with Go/Rust.

**Implementation principles**: base first, then packs; single source for base and pack definitions; declarative packs (cannot bypass security or audit); platform-native first with fallbacks when missing; configurable parameters; full audit trail; security shifted left; one active industry binding per tenant (chosen once at onboarding; switching is controlled).

### Architecture Diagram (SVG)

![Architecture](assets/diagrams/architecture.svg)

> Diagram labels are in Chinese; structure and layer names follow the architecture above.

## Initial Industry Packs

| No. | Industry Pack | Pack ID | Main Object (key) | Document |
|-----|---------------|---------|-------------------|----------|
| 01 | Textile | TEXT | Fabric No. / Order No. (fabric_no/order_no) | [`docs/行业包/02-纺织行业包.md`](docs/行业包/02-纺织行业包.md) |
| 02 | 3C | CONS | Work Order No. (work_order_no) | [`docs/行业包/03-3C行业包.md`](docs/行业包/03-3C行业包.md) |
| 03 | Charger | CHGR | Batch No. (batch_no) / Order No. | [`docs/行业包/04-充电器行业包.md`](docs/行业包/04-充电器行业包.md) |
| 04 | Lighting | LIGHT | Order No. (order_no) / Product Model | [`docs/行业包/05-照明灯具行业包.md`](docs/行业包/05-照明灯具行业包.md) |
| 05 | Furniture | FURN | Order No. (order_no) | [`docs/行业包/06-家具行业包.md`](docs/行业包/06-家具行业包.md) |
| 06 | Design | DSGN | Project No. (project_no) | [`docs/行业包/07-设计行业包.md`](docs/行业包/07-设计行业包.md) |
| 08 | Hardware Manufacturing | HW | Job No. (job_no) | [`docs/行业包/08-五金加工制造行业包.md`](docs/行业包/08-五金加工制造行业包.md) |
| 09 | Components | COMP | Order No. (order_no) | [`docs/行业包/09-元器件行业包.md`](docs/行业包/09-元器件行业包.md) |
| 10 | Handicraft | CRAFT | Order No. (order_no) | [`docs/行业包/10-手工品行业包.md`](docs/行业包/10-手工品行业包.md) |
| 11 | Toy Manufacturing | TOY | Order No. (order_no) | [`docs/行业包/11-玩具制造行业包.md`](docs/行业包/11-玩具制造行业包.md) |
| 12 | Packaging | PKG | Order No. (order_no) | [`docs/行业包/12-包装行业包.md`](docs/行业包/12-包装行业包.md) |
| 13 | Medical Device | MED | Order No. (order_no) | [`docs/行业包/13-医疗器械行业包.md`](docs/行业包/13-医疗器械行业包.md) |
| 14 | Garment | GARM | Order No. (order_no) | [`docs/行业包/14-服装行业包.md`](docs/行业包/14-服装行业包.md) |
| 07 | Mold | MOLD | Mold No. (mold_no) | [`docs/行业包/01-模具行业包.md`](docs/行业包/01-模具行业包.md) |

Every industry pack follows the same detailed template: positioning, end-to-end flow and state machine, entity dictionary (D series, universal support mapped to B tables), roles and entry points (R series), forms and cards (F series), automation triggers (A series), AI Agents (G series), dashboards and AI Q&A (DB series), coding rules/dictionaries/sample data, poka-yoke rules (PY series), onboarding & acceptance checklist, industry default parameters and decisions, phase-two extensions and repository rollout differences.

All 14 pack definitions have landed under `packs/{text,cons,chgr,light,furn,dsgn,hw,comp,craft,toy,pkg,med,garm,mold}/` (manifest + definition YAML + prompts + seed + tests) and pass validation, MemoryAdapter capability profiles and real-pack E2E (Feishu profile installs, MOLD→TEXT switch/rollback, DSGN upgrade/rollback, three-adapter in-memory gateway installs and drift).

## Core Capabilities

### Functional Design Diagram (SVG)

![Functional Design](assets/diagrams/functional-design.svg)

### Universal Base

| Module | Capabilities |
|--------|--------------|
| Tenants & packs | Tenant onboarding, pack registry/version/signature, compatibility checks, install preview, transactional install & rollback, single active industry binding per tenant, overrides (non-breaking customisation) |
| Admin industry onboarding | Select pack → install preview (tables/roles/forms/automations/Agents/dashboards/dictionaries) → parameters → confirm & approve → transactional install → initial import → self-check → activate; failed installs roll back with no partial state |
| Controlled switch & upgrade | Same-pack upgrade (preview → snapshot → migrate → verify → rollback); cross-pack switch (request → impact report → approval → freeze → snapshot/export → archive old pack read-only → install new pack → data mapping → verify → activate → audit → retention cleanup) |
| Universal tables & meta-model | B1-B20: tenants, users & orgs, roles & permissions, pack registry/binding/operations, attachments, notification templates/outbox/preferences, approval records, operation log, Agent runs, system params & coding rules, work calendar, data requests & destruction, partner master data, job runs & idempotency, enumerations, tenant overrides |
| Notifications & approvals | Templated notifications, outbox retry/receipts, escalation/reminders, quiet hours & digests, fallback channels, personal preferences; approval routing, transfer/withdraw/timeout reminders, platform approval adapter |
| Audit & security | Append-only operation log (tenant/pack version/platform/ before-after values/request ID/sensitive operations); Agent security, LLM data minimisation & redaction, tenant isolation, attachment & drawing protection, indirect prompt-injection defence, retention & destruction, supply-chain & pack signing |
| API security & rate limiting | Per-IP fixed-window inbound rate limiting with a separate login bucket (429 + Retry-After); AES-256-GCM request/response payload encryption middleware (optional strict mode); callback signature + timestamp/nonce replay protection with native Feishu/WeCom AES callback decryption; outbound platform token bucket; optional AES-GCM snapshot encryption at rest; Console/Admin API CSRF Origin/Referer same-origin checks and unified security headers (HSTS in production); unconfigured `vault:/kms:/secret:` secret references fail closed |
| Multi-provider LLM & config | 22 built-in international/Chinese LLM presets; Console `/console/llm` and `/admin/api/v1/llm-config` configure base URL, model and API key (`env:` reference or AES-256-GCM encrypted storage); runtime priority: console config > env/settings > preset defaults |
| Agent runtime | Unified tool gateway S1-S10, structured output schema validation, write allowlist, human confirmation gates, run records & human feedback, LLM evaluation gates |
| Dashboards & AI Q&A | Dashboard framework and read-only fallback page (single-flight anti-breakdown, negative caching anti-penetration, TTL jitter anti-avalanche, optional Redis), management AI Q&A (answers cite main object and record evidence) |
| Business kill switches | Nine runtime switches (`FEATURE_*_ENABLED`): forms & attachments, dashboards, AI Q&A/Agent, platform callbacks, initial import, compliance backup/restore, pack lifecycle writes, WeCom template wizard, notification delivery; disabled HTTP entries return 503 `FEATURE_DISABLED` and `/healthz` exposes status; notification delivery pauses while outbox rows stay pending for catch-up |
| Production scheduler, retention cleanup & real inspection | Background scheduler worker dispatches notifications, automation scans, approval timeouts and drift inspection per tenant (isolated failures, `JobRunState` global atomic locks preventing duplicate multi-instance runs, status on `/healthz` and `/metrics`); **persistent scheduler task queue** (`erik_scheduler_task`, Alembic 0005) with dedupe enqueue, tenant concurrency limits, lease heartbeat, timeout isolation, exponential-backoff retries, dead-letter `dead + alert_flag`, task history and manual rerun (CLI/API); automatic cleanup of expired sessions, audit logs, alert-free terminal job runs and terminal scheduler tasks (activity-time cutoff, bounded batches with criteria re-check, per-target isolation); multi-instance maintenance lock for backup/retention; DingTalk/Feishu/WeCom HTTP gateways implement `inspect_assets` inspection — core section failures report `ADAPTER_INSPECTION_FAILED`, optional section failures are stored in `errors` and reported as `ADAPTER_INSPECTION_PARTIAL` without false missing assets, and records are fetched on demand (reconcile only fetches the outbox) |
| Runtime switches & operations | Nine business switches support database runtime overrides (Alembic 0006 `erik_runtime_feature_switch`) + `/admin/api/v1/feature-switches` API + `/console/switches` + audit, effective without restart (2s cache TTL); notification channel health, single/batch failed outbox replay API and Console; automation rule list/toggle affecting `scan_due`/`handle_event` |
| Restore automation & LLM cost governance | `db backups` catalog and `db restore --input --target-url --confirm-restore [--allow-overwrite]` (SQLite atomic restore / PostgreSQL `pg_restore` + `PGPASSWORD`, overwrite protection); LLM token/cost/monthly metrics and `LLM_MONTHLY_TOKEN_BUDGET`/`LLM_MONTHLY_COST_BUDGET_USD` budget guard (`LLM_BUDGET_EXCEEDED`) plus Grafana panels |
| Billing, subscriptions & quotas | Alembic 0007 `erik_billing_plan`/`erik_tenant_subscription`/`erik_usage_event`; default plans (trial/starter/pro/enterprise), plan/subscription management, idempotent usage metering and monthly aggregation, `QUOTA_EXCEEDED` 429 quota guard (tenants without a subscription follow the trial plan limits; reservations serialize on the tenant row, using a write lock on SQLite), JSON/CSV billing export (SHA-256) with audit, Console `/console/billing` |
| Multi-tenant security & controlled access | Alembic 0008 `erik_impersonation_grant`/`erik_hosted_token_revocation`/`erik_hosted_form_nonce`; admin-controlled impersonation (TTL ≤3600s, reason required, no platform-admin impersonation, immediate revoke/stop, full audit); hosted form token `jti` revocation and nonce replay protection; cross-tenant denial `tenant.access_denied` audit and IDOR regression matrix |
| Platform resilience | Per-platform/tenant token-bucket quotas and global window quotas (with `REDIS_URL` set, tenant buckets and the global window are shared across workers via Redis with in-process fallback on outage; `PLATFORM_RATE_LIMITED` 429 + Retry-After, `PLATFORM_QUOTA_OVERRIDES` JSON overrides); shared circuit breaker state with Redis/memory fallback; `JobRunState` incremental drift/reconcile cursor; page size/count caps (`PLATFORM_PAGE_LIMIT_REACHED`); records remain opt-in |
| PostgreSQL 16 integration & pooling | `DB_POOL_SIZE`/`DB_MAX_OVERFLOW`/`DB_POOL_TIMEOUT`/`DB_POOL_RECYCLE`/`DB_POOL_PRE_PING`; real PostgreSQL 16 integration for Alembic upgrade/downgrade, concurrent locks/leases, JSON/timezone, retention SQL and QueuePool reuse/limits |
| Observability & compliance | Structured JSON logs (`request_id`/`trace_id`/request duration), W3C `traceparent` + `X-Trace-ID`; Prometheus `/metrics` for build info, process start, job/alerts, snapshots, audit, scheduler timestamps, LLM token/cost/budget, adapter latency/errors/rate-limit/circuit, notification sent/replay/backlog, backup result, scheduler queue/dead/lag and error counters; redacted structured error logs; `deploy/monitoring/alerts.yml` alert rules and 29-panel Grafana dashboard (including SLO/error-budget/burn-rate); **audit export** `/admin/api/v1/audit-logs/export` (JSON/CSV, PII masking, SHA-256, export audit), audit hash-chain verification and external archive, `/admin/api/v1/compliance/report`; security headers/CSRF/circuit breakers, controlled impersonation, hosted token revocation, TOTP MFA, read-only `auditor` role and production config fail-fast |
| Admin Console | Overview, tenants & onboarding wizard, initial import, pack catalog, upgrade/switch console, tenant overrides, audit query, platform credentials, jobs/alerts retry, tenant Agent run records, dashboard/Q&A insights, health/drift, archive cleanup, WeCom template import wizard, account self-service/user management, **task/alert center `/console/tasks` (filters/pagination, single/batch retry, audit), system diagnostics `/console/diagnostics`, billing & usage `/console/billing`, basic zh/en i18n and mobile layout, MFA account security `/console/account` (TOTP/recovery codes), customer success `/console/customer-success`, help center `/console/help` and read-only `auditor` role** |
| Enterprise login & read-only auditor | Alembic 0009 adds MFA fields to `erik_console_user` plus `erik_mfa_recovery_code`/`erik_mfa_challenge`; stdlib RFC 6238 TOTP (±1 step window, replay protection), one-time hashed recovery codes, short-lived login challenge `/admin/api/v1/auth/mfa/verify`, Console `/console/account` bind/rebind/disable/recovery-code flows and admin MFA reset (session revocation, audit); new read-only `auditor` role (read-only audit/tasks/diagnostics pages and GET APIs, compliance report/export; writes denied) |
| Tenant retention, legal hold & audit chain | Alembic 0010 adds `erik_tenant_retention_policy`/`erik_retention_run`/`erik_audit_archive` and `erik_runtime_audit_log` chain fields (`prev_hash`/`entry_hash`/`chain_seq`); per-tenant retention overrides with dry-run and legal hold (reason/operator/approval ref/expiry); SHA-256 hash chain appended per tenant with verification API/CLI (content/link tampering, missing rows, duplicate seq) and immutable external archive + manifest; compliance report extended with retention/chain/archive summaries |
| Customer success & tenant lifecycle | trial/active/grace/suspended/terminated state matrix synced with `Tenant`/`TenantSubscription`, idempotent same-state, 409 illegal transition, lazy expiry/grace and system audit; dual-approval data destruction after termination (pre-backup, deletion proof, verifiable digest); 6-factor explainable health score and section-degraded support diagnostics; Console `/console/customer-success`, `/console/help` and tenant-detail diagnostics entry |
| LLM governance & safety | Alembic 0011 adds `erik_prompt_template`/`erik_ai_eval_case`/`erik_ai_eval_run`/`erik_ai_feedback`; `erik_usage_event` persistently records tenant UTC monthly token/cost with global/plan/subscription quota overrides, suspended-subscription handling and `LLM_BUDGET_EXCEEDED` blocking (survives restarts); regex/heuristic content safety and indirect prompt-injection guard (standard/strict modes, input/output limits, secret redaction, system-prompt leakage and tool-payload blocking, audit) wired into AgentRunner/QA; prompt version create/publish/rollback, eval cases/runs and feedback summary APIs |
| SLO, drills & incident runbooks | `app/slo.py` provides HTTP/scheduler/notification/backup SLIs, error budgets and burn-rate, env config and missing-data degradation; `/metrics aiis_slo_*`, `GET /admin/api/v1/ops/slo`, CLI `slo report` and alert dedupe; `db drill` runs backup→verify→restore→integrity check in an isolated temp SQLite DB with RPO/RTO JSON, `drill fault` covers DB unavailable/scheduler error/notification failure; monitoring adds 10 alert rules and panels 26–29 plus 8 `docs/runbooks/` incident guides |
| Helm & blue-green release | `deploy/helm/ai-industry-saas/` production chart (non-root/read-only rootfs/seccomp/probes/resources/NetworkPolicy/PDB/HPA/TLS Ingress/built-in or external PostgreSQL·Redis/Secret refs/`values.schema.json`); `scripts/deploy_blue_green.py` supports dry-run, target slot clone/update, health/metrics/smoke gates, traffic switch, observation and automatic rollback with JSON audit report; `scripts/rotate_secrets.py` read-only validate/plan rotation tool |
| Service-hosted fallback | Capabilities missing or restricted on a platform fall back to hosted H5/Web forms, read-only dashboards, Q&A pages, message center, approval actions and scheduled scans without changing pack trigger semantics or acceptance criteria; WeCom smart-sheet creation restrictions are covered by template generation / import validation / takeover wizard |
| Security & reliability audit hardening (v2.11.0) | Fail-closed platform callback verification (unsigned fallbacks removed); production rejects `REPLACE_ME` placeholders and memory adapter mode; hosted form data scope/frozen-tenant read denial; compliance deletion matches identity/business-key fields only; backup export errors block verification/restore; Alembic 0012 unique audit-chain sequence + PostgreSQL lock; scheduled automations use WriteGate; tenant-scoped automation dedupe; dual-factor MFA and atomic challenges; atomic quota/restore tokens; outbox version claims; tenant-free `/metrics` blocked at ingress; PostgreSQL client + PGPASSWORD; Compose/Helm/K8s migration Jobs and `/livez` probes; real-service CI/Release tests |
| i18n, delete policy, record locks & rollback (v2.12.0) | API JSON errors default to English (`Accept-Language`/`?lang=zh` switches to Chinese, catalog coverage test enforced); every delete needs double confirmation: soft delete by default (`record_status=cancelled/voided`), hard delete only for super permission (`platform_admin`) with `confirm_text` equal to the record ID (409 `CONFIRM_REQUIRED`, non-super 403), across hosted API, Admin API and Console delete entrypoints; approval submit locks the business record (Alembic 0013 `erik_record_lock`; duplicate submit/edit/delete/action returns 423 `RECORD_LOCKED`; released on approve/reject/withdraw, admin unlock `DELETE /admin/api/v1/tenants/{id}/record-locks/{entity_key}/{record_id}?confirm=true`); standalone approval submit endpoint `POST /api/v1/approvals/{business_type}/{business_id}/submit` (validates entity role, form claim, record existence and data scope); failed automation action chains compensate in reverse order; Alembic 0014 control-plane user unique index `uq_console_user_tenant_username` and 0015 persistent idempotency records `erik_idempotency_record` (cross-worker replay); control-plane backups support `CONTROL_PLANE_BACKUP_OFFSITE_CMD` offsite copy hook (failures counted in backup failure metric and audit, visible in diagnostics) plus a new DR/PITR/degradation runbook; platform callbacks rebuild table refs from installed assets with retry semantics, approval routing uses server fields and serializes concurrent decisions, notification outbox dedupe uses a DB idempotency claim; legal hold blocks soft/hard delete, compliance requests and destruction; Compose loads `.env`, Helm defaults to single-replica RWO/Recreate (HPA/PDB off) with migrate Job network-policy labels, migration startup wait, Redis password config file and SMTP egress fixes; SLO/LLM-budget/backup-stale alerts fixed and `aiis_db_ok`, `aiis_job_run_state_recent_failed`, `aiis_http_server_errors_total` added; hosted-form validation/required boolean and console double-confirm/language persistence/no-store fixes |

### LLM Providers & Console Configuration (International + Chinese)

Built-in catalog of 22 provider presets (`app/v1/agents/provider_catalog.py`):

- **International**: OpenAI (GPT), Anthropic Claude, Google Gemini, Azure OpenAI, Mistral AI, Groq, xAI Grok
- **Chinese mainstream**: DeepSeek, Qwen / Tongyi (Alibaba Cloud Bailian), Zhipu GLM, Moonshot Kimi, Doubao (Volcengine Ark), Tencent Hunyuan, Baidu ERNIE (Qianfan), MiniMax, iFlytek Spark, Baichuan, Yi (01.AI)
- **Aggregator / local / custom**: OpenRouter, SiliconFlow, Ollama (local, no API key required), custom OpenAI-compatible endpoint

Configuration priority (highest first):

1. **Admin Console → LLM** (`/console/llm`, platform admin): select provider, base URL, model/deployment, API key, timeout and retries, enable/disable. Keys accept `env:VAR_NAME` references or plaintext input encrypted at rest with AES-256-GCM (`llm_config` table, Alembic 0003); pages, APIs and audit logs only show masked flags.
2. **Admin API**: `GET/PUT /admin/api/v1/llm-config`, `GET /admin/api/v1/llm-config/providers` (platform admin).
3. **Environment variables / settings**: `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY` (`env:NAME` supported), or provider-specific variables (`DEEPSEEK_API_KEY`, `DASHSCOPE_API_KEY`, `ZHIPU_API_KEY`, `MOONSHOT_API_KEY`, `ARK_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `AZURE_OPENAI_API_KEY`, etc.).
4. **Preset defaults**: fall back to the preset base URL/model when not configured; Azure OpenAI requires resource endpoint (base URL) + deployment name (model); Ollama needs no key.

> Most Chinese providers expose OpenAI-compatible endpoints; Azure uses the `api-key` header and `/openai/deployments/{deployment}` path. AI Q&A and Agent runtime resolve providers through the same priority order.

### Industry Packs (included in every pack)

- **Entity dictionary**: 25-35 tables (core business tables + industry support/base tables), fields/enums/relations/validation/views, universal support mapped to B tables
- **Flows and roles**: end-to-end flow, main state machine and exception paths, 14-18 roles with entry points/data scope/dynamic grants
- **Forms and automations**: 26-32 forms/cards, 22-27 automation triggers, notification and approval loops
- **AI Agents**: 8-9 industry Agents (inspection, reminders, summaries, advice, retrospective, Q&A)
- **Dashboards and poka-yoke**: 9-11 dashboards, 24-28 poka-yoke rules (coding/master data/attachments/numbers/dates/scan/state machine/approval/permissions/AI, etc.)
- **Onboarding**: preview checklist, default parameters, install checklist and acceptance checklist when selecting an industry in the admin console

## Applicable Industries

Fourteen initial industry packs, each independently enabled:

1. **Textile**: weaving/dyeing/finishing; fabric/order as main keys; sampling-purchase-weaving-dyeing-fabric inspection-shipping
2. **3C**: consumer electronics/accessories/smart hardware manufacturing; work order as main key; NPI-BOM-purchase-IQC-SMT/assembly-test-shipping-ECN/traceability
3. **Charger**: power adapters/chargers/fast chargers/wireless charging; batch as main key; spec review-purchase-IQC-assembly-burn-in/safety-shipping-certification traceability
4. **Lighting**: LED fixtures/commercial/outdoor/home lighting; order as main key; design/selection-purchase-assembly-burn-in/photometric testing-shipping-engineering installation
5. **Furniture**: custom/panel/solid-wood/upholstered furniture; order as main key; measurement-splitting-cutting/edge-banding/drilling-finishing/assembly-packing-delivery/installation
6. **Design**: brand/graphic/industrial/spatial/UI design services; project as main key; lead-proposal-contract-kickoff-design review-delivery/acceptance-payment
7. **Mold**: injection/die-cast/stamping/blow molding mold manufacturing; mold number as main key; design-purchase-machining-outsourcing-delivery end-to-end
8. **Hardware Manufacturing**: stamping/CNC/welding/surface-treatment outsourcing; job number as main key; drawing review-purchase-production-qc-shipping
9. **Components**: resistors/capacitors/inductors/connectors manufacturing; order as main key; spec confirmation-purchase-production-electrical testing-qc-shipping
10. **Handicraft**: wood/ceramic/textile handicraft customization; order as main key; requirement confirmation-sampling-material preparation-handmaking-qc-packing-shipping
11. **Toy Manufacturing**: plush/plastic/electronic/educational toys; order as main key; design review-purchase-production-safety testing-qc-shipping-recall
12. **Packaging**: corrugated cartons/color boxes/bags/labels; order as main key; design proofing-purchase-printing/die-cutting/gluing-qc-shipping
13. **Medical Device**: medical device manufacturing; order as main key; tech review-purchase-production-sterilization-qc-release-shipping-adverse events
14. **Garment**: garment sampling and manufacturing; order as main key; sample confirmation-fabric/trim purchase-cutting/sewing/finishing-qc-packing/shipping

More industries can be added via the pack spec.

## Request Lifecycle

![Request Lifecycle](assets/diagrams/request-lifecycle.svg)

## Lifecycle

![Lifecycle](assets/diagrams/lifecycle.svg)

## Project Directory

```text
ai-industry-saas/
├── README.md / README_EN.md      # Chinese / English project README
├── app/                          # Python 3.12 + FastAPI service
│   ├── main.py                   # App factory, router registration, /healthz, /metrics, Console pages
│   ├── config.py / db.py / models.py / errors.py / constants.py
│   │                             # Settings, SQLAlchemy session, B1-B20 control-plane models, error codes, constants (incl. API version)
│   ├── security.py / audit.py / secrets.py  # Console password/session/RBAC, runtime audit (shared across versions), fail-closed secret reference resolution
│   ├── cache.py / crypto.py / ratelimit.py
│   │                             # JSON cache (single-flight / negative cache / TTL jitter, optional Redis), AES-256-GCM payload & snapshot encryption, inbound limiter & outbound token bucket
│   ├── adapters/                 # Platform adapter layer S9 contracts & implementations (shared across versions)
│   │   ├── base.py / capabilities.py / registry.py
│   │   ├── memory.py             # In-memory adapter (default for dev/test/demo)
│   │   ├── dingtalk.py           # DingTalk reference adapter (injectable InMemory/HTTP gateway)
│   │   ├── feishu.py / feishu_gateway.py   # Feishu adapter (injectable InMemory/HTTP gateway)
│   │   └── wecom.py / wecom_gateway.py     # WeCom adapter (smart sheet workaround + capability fallbacks)
│   ├── v1/                       # v1 business directory (matches /api/v1 and /admin/api/v1; v2 adds app/v2 in parallel)
│   │   ├── __init__.py           # v1 version marker
│   │   ├── api/                  # v1 HTTP APIs
│   │   │   ├── auth.py           # /admin/api/v1/auth/* login/logout/me
│   │   │   ├── admin.py          # /admin/api/v1/*: pack validate/publish, tenants, preview/install/activate/health, capability matrix
│   │   │   ├── pack_lifecycle.py # /admin/api/v1/*: overrides, same-pack upgrade, controlled switch, archive cleanup, drift
│   │   │   ├── console_admin.py  # /admin/api/v1/*: audit logs, platform credentials, jobs, agent runs, insights
│   │   │   ├── llm_config.py     # /admin/api/v1/llm-config: LLM config read/write and provider catalog
│   │   │   ├── imports.py        # /admin/api/v1/*: INIT7 import template / dry-run / batch import
│   │   │   ├── compliance.py     # /admin/api/v1/*: B16 data requests, tenant backup/verify/restore
│   │   │   ├── forms.py          # Hosted forms/attachments/dictionaries/work calendar/dashboard/Q&A pages + /api/v1/* endpoints
│   │   │   ├── callbacks.py      # POST /api/v1/platform/{platform}/callback unified callback entry
│   │   │   ├── qa.py             # POST /api/v1/qa/ask, /api/v1/qa/feedback
│   │   │   └── deps.py / utils.py
│   │   ├── pack/                 # Pack engine S10
│   │   │   ├── manifest.py / validator.py / registry.py / installer.py / base_tables.py / snapshot.py
│   │   │   ├── override.py       # B20 tenant override layer (validate/approve/apply/rollback/upgrade compatibility)
│   │   │   ├── upgrade.py        # IP7 same-pack upgrade (diff/snapshot/incremental apply/compensation/rollback)
│   │   │   ├── switch.py         # SW1-SW10 controlled switch and archive cleanup
│   │   │   ├── drift.py          # health drift inspection / reconcile / repair plan
│   │   │   └── imports.py        # INIT7 initial import (template/validation/batch/idempotency/compensation/B12)
│   │   ├── flow/                 # Flow & write-back framework
│   │   │   ├── state_machine.py / write_gate.py / records.py
│   │   │   └── notifications.py / channels.py / approval.py / automation.py / callbacks.py / callback_security.py
│   │   ├── agents/               # Agent runtime & tool gateway
│   │   │   ├── tools.py / providers.py / provider_catalog.py / runner.py / qa.py
│   │   │   # provider_catalog.py: 22 international/Chinese LLM presets (OpenAI/Claude/Gemini/DeepSeek/Qwen/GLM/Kimi/Doubao etc.)
│   │   ├── tenants.py            # Tenant service
│   │   ├── hosted_forms.py       # Service-hosted forms/dashboards/Q&A pages (60s dashboard cache, single-flight, TTL jitter, optional Redis, data-scope filtering)
│   │   ├── llm_config.py         # LLM config service: encrypted storage/masking/priority resolution/Console `/console/llm` routes
│   │   ├── backup_runner.py      # Automatic tenant backup/retention maintenance loop (multi-instance global lock + isolated backups + expired snapshot pruning)
│   │   ├── scheduler_runner.py   # Production scheduler worker (notifications/automations/approval timeouts/drift + global lock/lease heartbeat + status/metrics)
│   │   ├── scheduler_queue.py    # Persistent scheduler task queue (dedupe enqueue/lease claim/concurrency/retry backoff/DLQ/history/manual rerun)
│   │   ├── runtime_switches.py   # Runtime feature switch overrides (DB persistence, cache refresh, audit, no restart)
│   │   ├── billing.py / billing_support.py # plans, tenant subscriptions, idempotent usage metering, quota guard, billing export (Alembic 0007)
│   │   ├── impersonation.py / hosted_security.py # controlled impersonation, hosted token revocation and form nonces (Alembic 0008)
│   │   ├── console_tasks.py / console_diagnostics.py / console_billing.py # Console task center, diagnostics and billing pages
│   │   ├── console_i18n.py       # lightweight Console zh/en i18n
│   │   ├── mfa.py                # TOTP MFA, recovery codes and login challenge (Alembic 0009)
│   │   ├── retention_policy.py / audit_chain.py / audit_archive.py # tenant retention policies, legal hold, audit hash chain and external archive (Alembic 0010)
│   │   ├── ai_governance.py / agents/safety.py # prompt versioning, eval cases/feedback, content safety and injection guard (Alembic 0011)
│   │   ├── customer_success*.py  # customer success lifecycle, health score, support diagnostics and destruction approvals
│   │   ├── slo.py / drill.py / fault_drill.py # SLO error budgets, backup/restore drills and fault injection drills
│   │   ├── console_customer_success.py # Console customer success and help center pages
│   │   ├── pack/inspection_cursor.py # incremental drift/reconcile inspection cursor
│   │   ├── obs_metrics.py        # adapter/notification/backup/scheduler/error observability counters
│   │   ├── console_ops.py        # Console notification channel health/replay and automation rule services + page routes
│   │   ├── llm_usage.py          # LLM token/cost/monthly counters and budget guard
│   │   ├── platform_credentials.py # Runtime platform credential resolution (tenant overrides global, secret_ref resolution, per-tenant HTTP adapter)
│   │   ├── db_backup.py          # Control-plane DB backup (SQLite online backup / PostgreSQL pg_dump) and verification
│   │   ├── compliance_audit.py   # Audit export (JSON/CSV, PII masking, SHA-256) and compliance summary report
│   │   ├── data_classification.py # Field classification and PII/sensitive-text redaction utilities
│   │   ├── api/console_ops.py    # Channel health/replay and automation rule APIs
│   │   ├── console_lifecycle.py  # Console tenant wizard/detail/upgrade/switch/override/archive/drift routes
│   │   ├── console_admin.py      # Console audit/credentials/jobs/agent-runs/insights routes and queries
│   │   ├── console_import.py     # Console initial import page routes
│   │   ├── console_wecom.py      # Console WeCom template import wizard page routes
│   │   ├── compliance.py         # B16 data requests and tenant backup/restore service
│   │   ├── feature_switches.py   # Nine business kill switches, path matching and service guards
│   │   ├── retention.py          # Control-plane runtime retention cleanup (sessions/audit/terminal jobs/terminal scheduler tasks)
│   │   ├── wecom_template*.py    # WeCom smart-sheet template generation/import validation/takeover services
│   │   └── api/messages.py / api/approvals.py  # Hosted message center/notification preferences/read and approval query/action APIs
│   └── console_templates/        # Jinja2 pages (Console + console_llm + tenant_wecom_template + hosted_messages + hosted form/dashboard/Q&A pages)
├── packs/                        # 14 industry packs (uniform layout: manifest + definition YAML + prompts + tests)
│   ├── text/                     # TEXT textile pack (31 / 16 / 32 / 24 / 8 / 9 / 24)
│   ├── cons/                     # CONS 3C pack (35 / 17 / 30 / 26 / 9 / 10 / 28)
│   ├── chgr/                     # CHGR charger pack (32 / 18 / 32 / 27 / 9 / 11 / 26)
│   ├── light/                    # LIGHT lighting pack (29 / 17 / 30 / 26 / 9 / 10 / 28)
│   ├── furn/                     # FURN furniture pack (31 / 18 / 32 / 27 / 9 / 11 / 28)
│   ├── dsgn/                     # DSGN design pack (26 / 14 / 29 / 25 / 9 / 10 / 26)
│   ├── hw/                       # HW hardware manufacturing pack (23 / 12 / 26 / 20 / 6 / 7 / 12)
│   ├── comp/                     # COMP components pack (24 / 12 / 26 / 20 / 6 / 7 / 12)
│   ├── craft/                    # CRAFT handicraft pack (22 / 12 / 26 / 20 / 6 / 7 / 12)
│   ├── toy/                      # TOY toy manufacturing pack (24 / 12 / 26 / 20 / 6 / 7 / 12)
│   ├── pkg/                      # PKG packaging pack (22 / 12 / 26 / 20 / 6 / 7 / 12)
│   ├── med/                      # MED medical device pack (23 / 12 / 26 / 20 / 6 / 7 / 12)
│   ├── garm/                     # GARM garment pack (22 / 12 / 26 / 20 / 6 / 7 / 12)
│   └── mold/                     # MOLD mold pack (25 tables / 14 roles / 26 forms / 22 automations / 8 Agents / 9 dashboards / 24 poka-yoke)
├── alembic/                      # Alembic environment and control-plane migrations (0001 initial + 0002 pack_archive + 0003 llm_config + 0004 erik_ table prefix + 0005 scheduler_task_queue + 0006 runtime_feature_switches + 0007 billing + 0008 security + 0009 mfa + 0010 compliance + 0011 ai_governance)
├── install.sh                    # One-click installer (local SQLite / Docker Compose; generates secure .env, migrates and starts)
├── tests/                        # 968 tests (local 960 passed + 8 skipped; contract/engine/P4 lifecycle/INIT7 import/Console/notifications/compliance-backup/performance/security hardening/LLM providers & config/obfuscated release/real-pack E2E/OpenAPI & migrations/retention cleanup/HTTP inspection/WeCom wizard/business kill switches/scheduler/production hardening/platform credentials runtime/account security/hosted messages & approvals/billing & quotas/security isolation/platform resilience/Console task center & diagnostics/PostgreSQL 16 integration/MFA & auditor/retention & audit chain/AI governance/customer success/SLO & drills/Helm & blue-green)
├── docs/                         # Blueprint / industry packs / detailed design / operations runbook / incident runbooks (runbooks/)
├── assets/pet/                   # Independent project pet assets (zh/ and en/)
├── assets/diagrams/              # README SVG diagrams: architecture / functional design / request lifecycle / lifecycle
├── scripts/                      # Release helper scripts (validation/migration guard/build-time obfuscation/blue-green deploy/secret rotation)
├── deploy/k8s/                   # Hardened K8s manifests (non-root/read-only root filesystem/probes/NetworkPolicy/PDB/HPA/Ingress/Kustomize)
├── deploy/helm/                  # Production Helm chart (security baseline/probes/NetPol/PDB/HPA/TLS Ingress/built-in or external PG·Redis/values.schema.json)
├── deploy/monitoring/            # Prometheus alert rules, Grafana dashboard and metric notes
├── Dockerfile / docker-compose.yml   # API / PostgreSQL 16 / Redis (configurable API_PORT, required secrets)
├── requirements.txt / requirements-dev.txt / pyproject.toml
├── .env.example / .gitignore
└── .github/workflows/ci.yml + release.yml  # Quality/integration/security scan/image build and release pipelines + release.yml  # Quality/integration/security scan/image build and release pipelines
```

## Installation and Usage

### One-click installation (recommended)

On Linux / macOS / WSL, one command installs dependencies, generates strong random secrets and an initial admin password, validates and runs migrations, initializes the database and starts the service:

```bash
curl -fsSL https://raw.githubusercontent.com/erikwang2013/ai-industry-saas/main/install.sh | bash
```

Or clone and run:

```bash
git clone https://github.com/erikwang2013/ai-industry-saas.git
cd ai-industry-saas
./install.sh
```

Common options:

```bash
./install.sh --docker                  # Docker Compose (PostgreSQL 16 + Redis + API; generates production .env)
./install.sh --port 8000 --host 0.0.0.0
./install.sh --no-start                # local install+migrate or Docker build only, no start
./install.sh --foreground              # run in foreground (default: background + wait for /healthz)
./install.sh --dir /opt/ai-industry-saas
./install.sh --dry-run                 # print plan only
./install.sh --help
```

The installer will:

1. Generate `.env` (mode 600; strong random `SECRET_KEY`, `BOOTSTRAP_ADMIN_PASSWORD`, `SNAPSHOT_ENCRYPTION_KEY`; existing `.env` is preserved)
2. In local mode create `.venv` and install `requirements.txt` (prefer `uv`, fallback Python 3.12 `venv`), run `scripts/migration_guard.py check` and `alembic upgrade head`
3. In local mode start the service in background and wait for `/healthz`; Docker mode runs `docker compose up -d --build`
4. Print Console URL, admin username and initial password (change it immediately after login)

Stop local background service: `kill $(cat data/server.pid)`; logs: `data/server.log`. On Windows use WSL2 / Git Bash for local mode, or Docker Desktop with `./install.sh --docker` inside the repository.

### 1. Requirements

- Python 3.12+ (`uv` recommended for virtualenv management)
- SQLite (default, zero-config) or PostgreSQL 16 (recommended for production / Docker)
- Optional: Docker + Docker Compose
- Local dev/test defaults to `ADAPTER_MODE=memory` (production rejects memory): no DingTalk / WeCom / Feishu account is needed to exercise pack install, activation and business flows

### 2. Local Installation

```bash
git clone https://github.com/erikwang2013/ai-industry-saas.git
cd ai-industry-saas

# Recommended: create a virtualenv and install dependencies with uv
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -r requirements-dev.txt

# Or use standard venv + pip
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
```

Copy the environment template and adjust `SECRET_KEY`, `BOOTSTRAP_ADMIN_PASSWORD`, `DATABASE_URL`, etc.:

```bash
cp .env.example .env
mkdir -p data
```

Key settings:

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./data/runtime.db` | Runtime control-plane DB; production example `postgresql+psycopg://aiis:aiis@localhost:5432/aiis` |
| `SECRET_KEY` | `change-me-in-production` | Session/signature secret; must be changed in production |
| `BOOTSTRAP_ADMIN_USERNAME` / `BOOTSTRAP_ADMIN_PASSWORD` | `admin` / `admin123456` | Platform admin created on first startup; change immediately |
| `ADAPTER_MODE` | `memory` (dev/test; rejected in production) | `memory` in-memory adapter / `dingtalk` DingTalk / `feishu` Feishu / `wecom` WeCom adapter |
| `LLM_PROVIDER` | `anthropic` | LLM provider preset (`openai`/`anthropic`/`gemini`/`deepseek`/`qwen`/`zhipu`/`moonshot`/`doubao`/`hunyuan`/`ernie`/`ollama` etc.; see Console `/console/llm`; console config wins when enabled) |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | empty | LLM endpoint base URL, model and API key (`env:NAME` supported; provider-specific env vars such as `DEEPSEEK_API_KEY` / `DASHSCOPE_API_KEY` also work) |
| `FEATURE_*_ENABLED` / `RETENTION_ENABLED` | `true` | Nine business kill switches and retention cleanup settings (see configuration notes below) |

### 3. Start and Verify

```bash
# Run the full test suite (pytest -q -rs; CI runs on push/PR with Helm and PostgreSQL/Redis service containers; Release verify uses the same real services)
.venv/bin/pytest -q -rs

# Control-plane database migrations (Alembic 0001..0015 (incl. 0012 audit_chain_unique, 0013 record_lock, 0014 console_user_unique_index, 0015 idempotency_record); SQLite by default)
.venv/bin/alembic upgrade head

# Start the service (default http://127.0.0.1:8000)
.venv/bin/python -m app.cli serve --host 127.0.0.1 --port 8000
```

On first startup the service creates tables, seeds the platform capability matrix and creates platform admin `admin` (default password `admin123456`; change it immediately). Then open:

- Console: `http://127.0.0.1:8000/console/login`
- Health check: `http://127.0.0.1:8000/healthz`
- Metrics: `http://127.0.0.1:8000/metrics`

Press `Ctrl+C` to stop the local service.

### 4. Docker Deployment

```bash
# Set SECRET_KEY, POSTGRES_PASSWORD, BOOTSTRAP_ADMIN_PASSWORD, etc. in .env or the shell as needed
docker compose up --build -d

# Check status and logs
docker compose ps
docker compose logs -f api

# Stop and remove containers (keeps the pgdata volume)
docker compose down
```

`docker compose` starts the API (port 8000) and PostgreSQL 16, with data persisted in the `pgdata` volume. You can also run a single container (SQLite by default, with the data directory mounted to a volume):

```bash
docker build -t ai-industry-saas .
docker run -d --name aiis -p 8000:8000 --env-file .env -v aiis-data:/app/data ai-industry-saas
```

Note: mount `/app/data` when using SQLite inside the container; set `DATABASE_URL` in `.env` to connect to an external PostgreSQL.

### 5. First-Time Flow (Industry Onboarding)

Open `http://127.0.0.1:8000/console/login` after startup, or use the CLI/HTTP API:

1. **Validate and publish an industry pack** (CONS / 3C as example):
   ```bash
   .venv/bin/python -m app.cli pack validate packs/cons
   .venv/bin/python -m app.cli pack publish packs/cons
   ```
2. **Create a tenant** (platform can be `dingtalk` / `wecom` / `feishu`; `data.id` in the response is the `<TENANT_ID>` below):
   ```bash
   curl -s -c /tmp/aiis.cookie -X POST http://127.0.0.1:8000/admin/api/v1/auth/login \
     -H 'Content-Type: application/json' \
     -d '{"username":"admin","password":"admin123456"}'
   curl -s -b /tmp/aiis.cookie -X POST http://127.0.0.1:8000/admin/api/v1/tenants \
     -H 'Content-Type: application/json' \
     -d '{"tenant_code":"demo","name":"Demo Tenant","platform":"dingtalk","platform_tenant_key":"corp-demo"}'
   ```
3. **Install preview** (returns `confirm_token`, resource plan, fallback items and rollback plan; no platform writes):
   ```bash
   curl -s -b /tmp/aiis.cookie -X POST http://127.0.0.1:8000/admin/api/v1/tenants/<TENANT_ID>/pack-preview \
     -H 'Content-Type: application/json' -d '{"pack_id":"CONS","version":"1.0.0"}'
   ```
4. **Confirm install** (replace `<CONFIRM_TOKEN>`; requires an idempotency key):
   ```bash
   curl -s -b /tmp/aiis.cookie -X POST http://127.0.0.1:8000/admin/api/v1/tenants/<TENANT_ID>/pack-install \
     -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-install-1' \
     -d '{"pack_id":"CONS","version":"1.0.0","params":{},"confirm_token":"<CONFIRM_TOKEN>","idempotency_key":"demo-install-1"}'
   ```
5. **Self-check and activate** (`<OPERATION_ID>` is `operation_id` from the install response):
   ```bash
   curl -s -b /tmp/aiis.cookie http://127.0.0.1:8000/admin/api/v1/pack-operations/<OPERATION_ID>/health
   curl -s -b /tmp/aiis.cookie -X POST http://127.0.0.1:8000/admin/api/v1/tenants/<TENANT_ID>/activate \
     -H 'Content-Type: application/json' -d '{"operation_id": <OPERATION_ID>}'
   ```
   After activation the tenant becomes `active`, bound to `CONS@1.0.0`; inspect health via
   `GET /admin/api/v1/tenants/<TENANT_ID>/health`.

### 6. Entry Points and APIs

> **API versioning**: all JSON APIs carry a version prefix — service APIs are `/api/v1/*`, Console admin APIs are `/admin/api/v1/*` (constants `API_PREFIX` / `ADMIN_API_PREFIX` in `app/constants.py`). Business directories are versioned in lockstep: v1 API routers live in `app/v1/api/`, v1 business services in `app/v1/pack/`, `app/v1/flow/` and `app/v1/agents/`, while the shared kernel (config/models/adapters/audit) stays in `app/`; a future v2 adds `app/v2/` in parallel. `/healthz`, `/metrics`, Console pages (`/console/*`) and hosted HTML pages (`/f/*`, `/dashboard/*`, `/qa/*`) are unversioned.

- **Console**: `/console/login`; after login view overview, tenants, packs, operations, audit, platform credentials, LLM configuration and jobs (`/console/`, `/console/tenants`, `/console/packs`, `/console/operations`, `/console/audit`, `/console/credentials`, `/console/llm`, `/console/jobs`). The tenant detail page `/console/tenants/{id}` integrates the onboarding wizard, initial import, install progress & self-check, same-pack upgrade, controlled switch, tenant overrides, archive cleanup, drift inspection, Agent run records and dashboard/Q&A insights; WeCom tenants additionally get `/console/tenants/{id}/wecom-template` for the template import wizard. `/console/llm` configures provider, base URL, model, API key (`env:` reference or encrypted storage), timeout and retries.
- **Service-hosted pages** (form token required; platform OAuth SSO pending):
  - Form: `/f/{tenant_code}/{form_code}?token=...`
  - Message center: `/messages/{tenant_code}?token=...`
  - Read-only dashboard: `/dashboard/{tenant_code}/{dashboard_code}?token=...`
  - AI Q&A: `/qa/{tenant_code}?token=...`
- **Service APIs**:
  - Form schema/submit/action: `GET /api/v1/forms/{form_code}/schema`, `POST /api/v1/forms/{form_code}/submit`, `POST /api/v1/forms/{form_code}/actions/{action}`
  - Attachments: `POST /api/v1/attachments`, `GET /api/v1/attachments/{id}/download`
  - Dictionaries/work calendar/meta/dashboards: `/api/v1/meta/*`, `/api/v1/work-calendar`, `/api/v1/dashboards/{code}/data`
  - Platform callback: `POST /api/v1/platform/{platform}/callback`
  - AI Q&A: `POST /api/v1/qa/ask`, `POST /api/v1/qa/feedback` (`X-Form-Token` or `Authorization: Bearer <token>`)
  - Health and metrics: `GET /healthz`, `GET /metrics`
- **Console admin APIs (pack lifecycle, P4)**:
  - Tenant overrides: `GET/POST /admin/api/v1/tenants/{tenant_id}/pack-overrides`, `POST /admin/api/v1/pack-overrides/{id}/approve|rollback`, `GET /admin/api/v1/tenants/{tenant_id}/pack-overrides/upgrade-compat`
  - Same-pack upgrade: `POST /admin/api/v1/tenants/{tenant_id}/pack-upgrade/preview|execute`, `POST /admin/api/v1/tenants/{tenant_id}/pack-upgrade/{op_id}/rollback`
  - Controlled switch: `POST /admin/api/v1/tenants/{tenant_id}/pack-switch/requests`, `GET|POST /admin/api/v1/pack-switch/{op_id}/impact`, `POST /admin/api/v1/pack-switch/{op_id}/approve|reject|freeze|snapshot|archive|install|mapping-preview|migrate|activate|rollback`
  - Archives & cleanup: `GET /admin/api/v1/archives`, `POST /admin/api/v1/archives/{id}/cleanup-request|cleanup-approve|cleanup`
  - Drift & reconcile: `GET /admin/api/v1/tenants/{tenant_id}/drift`, `POST /admin/api/v1/tenants/{tenant_id}/drift/inspect`, `GET|POST /admin/api/v1/tenants/{tenant_id}/reconcile`
  - Messages & preferences: `GET /api/v1/notifications`, `POST /api/v1/notifications/{id}/read`, `GET/PUT /api/v1/me/notification-preferences`
  - Hosted approvals: `GET /api/v1/approvals/{business_type}/{business_id}`, `POST /api/v1/approvals/{business_type}/{business_id}/{action}` (approve/reject/transfer/withdraw)
- **Console admin APIs (operations & compliance)**:
  - Audit/credentials/jobs/agents: `GET /admin/api/v1/audit-logs`, `GET/POST/PUT/DELETE /admin/api/v1/platform-credentials`, `GET /admin/api/v1/jobs`, `POST /admin/api/v1/jobs/{id}/retry`, `GET /admin/api/v1/tenants/{id}/agent-runs`, `GET /admin/api/v1/tenants/{id}/insights`
  - Accounts & users: `POST /admin/api/v1/auth/change-password`, `GET /admin/api/v1/auth/sessions`, `POST /admin/api/v1/auth/revoke-sessions`, `GET/POST /admin/api/v1/console-users`, `PUT/DELETE /admin/api/v1/console-users/{id}` (platform admin only, last-admin/self-disable protection, audit; Console pages `/console/account`, `/console/users`)
  - Scheduler task queue: `GET /admin/api/v1/scheduler-tasks` (filters/pagination), `POST /admin/api/v1/scheduler-tasks/{task_id}/retry` (platform admin only, audited)
  - Audit export & compliance report: `GET /admin/api/v1/audit-logs/export` (`format=json|csv`, tenant/date/action/result/limit filters, PII masking, sha256), `GET /admin/api/v1/compliance/report`
  - Runtime feature switches: `GET /admin/api/v1/feature-switches`, `PUT/DELETE /admin/api/v1/feature-switches/{key}` (platform admin, runtime override + audit, no restart; Console `/console/switches`)
  - Channel health/replay & automation rules: `GET /admin/api/v1/tenants/{id}/notification-channels/health`, `GET /admin/api/v1/tenants/{id}/notification-outbox`, `POST /admin/api/v1/tenants/{id}/notification-outbox/{record_id}/replay`, `POST .../notification-outbox/replay-failed`, `GET /admin/api/v1/tenants/{id}/automations`, `PUT .../automations/{rule_code}` (Console `/console/channels`, `/console/automations`)
  - LLM configuration: `GET/PUT /admin/api/v1/llm-config`, `GET /admin/api/v1/llm-config/providers` (platform admin; keys only return masked flags / `env:` references)
  - Initial import: `GET /admin/api/v1/tenants/{id}/import/template/{entity}`, `POST .../import/dry-run`, `POST .../import`
  - WeCom template import wizard: `GET /admin/api/v1/tenants/{id}/wecom-template`, `GET .../wecom-template/export`, `POST .../wecom-template/validate`, `POST .../wecom-template/takeover` (Console page `/console/tenants/{id}/wecom-template`)
  - Data requests & backup: `GET/POST /admin/api/v1/tenants/{id}/data-requests`, `POST .../data-requests/{req_id}/approve|reject|execute`, `POST /admin/api/v1/tenants/{id}/backup`, `GET /admin/api/v1/snapshots/{snapshot_id}/verify`, `POST .../backup/{snapshot_id}/restore-dry-run|restore`
- **CLI**:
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

### 7. Configuration and Adapters

- Environment variables are listed in [`.env.example`](.env.example): `DATABASE_URL`, `SECRET_KEY`, `CONFIRM_TOKEN_TTL_SECONDS`, platform credential references, `ADAPTER_MODE`, `LLM_PROVIDER`, etc.
- `ADAPTER_MODE=memory` (dev/test default; rejected in production): local in-memory adapter for development/testing/demo; tenant data is namespace-isolated.
- `ADAPTER_MODE=dingtalk|feishu|wecom`: the corresponding platform adapter (all provide injectable InMemory/HTTP gateways and pass the same S9 contract suite, including `update_field`/`update_table`; all three HTTP gateways implement paginated `inspect_assets` inspection: core tables/fields/opt-in records failures surface as `ADAPTER_INSPECTION_FAILED`, optional views/forms/permissions/users/departments/automations/dashboards/approvals failures are recorded in `snapshot.errors` and reported as `ADAPTER_INSPECTION_PARTIAL` without false missing assets; records are fetched on demand and reconcile only fetches the outbox; real open-platform endpoints, signing/event encryption and credentials must be verified against the P0 capability matrix and live sandboxes).
- Production config validation & container hardening: with `APP_ENV=production` startup fails fast when `SECRET_KEY` (>=16 chars, not default, not a REPLACE_ME placeholder), `BOOTSTRAP_ADMIN_PASSWORD` (non-default, >=8 chars, not all digits/placeholder), `SNAPSHOT_ENCRYPTION_KEY`, `API_ENCRYPTION_KEY` or a real `ADAPTER_MODE` (memory rejected) are missing/weak; Compose/Helm/K8s run a migration Job with `DB_AUTO_INIT=false`, and probes use `/livez` plus `/healthz`; the Dockerfile runs as non-root user `app` with write-restricted app directories; `docker-compose.yml` requires explicit `POSTGRES_PASSWORD`/`SECRET_KEY`/`BOOTSTRAP_ADMIN_PASSWORD`/`SNAPSHOT_ENCRYPTION_KEY`/`REDIS_PASSWORD` and enables Redis AOF persistence + `requirepass`.
- Structured logging & request metrics: `LOG_LEVEL` (default `INFO`), `LOG_FORMAT=text|json` (production compose defaults to `json`; JSON lines include `request_id/method/path/status/duration_ms`), `LOG_REQUESTS` (default `true`); `/healthz` returns app `version` and `core_version`; `/metrics` adds `aiis_http_request_duration_seconds_sum`/`aiis_http_request_duration_seconds_count`.
- Production scheduler & maintenance locks: `SCHEDULER_ENABLED` (default `true`), `SCHEDULER_INTERVAL_SECONDS` (default `0`, falls back to `SCHEDULER_SCAN_INTERVAL_MINUTES × 60`, default 600s), `SCHEDULER_LOCK_TTL_SECONDS` (default `1800`); the scheduler worker runs notification dispatch, automation scans, approval timeout checks and drift inspection per tenant with automatic lease heartbeat; `/healthz` exposes `scheduler` status/loop counts and `/metrics` exposes `aiis_scheduler_running`/`aiis_scheduler_loops_total`/`aiis_feature_enabled` etc.; CLI `scheduler run`/`scheduler status`/`scheduler tasks`/`scheduler retry`; backup/retention maintenance uses a `maintenance:global` lock with heartbeat.
- Scheduler task queue: `SCHEDULER_TENANT_CONCURRENCY` (default `1`), `SCHEDULER_MAX_ATTEMPTS` (default `3`), `SCHEDULER_RETRY_BASE_SECONDS` (default `30`), `SCHEDULER_TASK_TIMEOUT_SECONDS` (default `60`), `SCHEDULER_TASK_LEASE_TTL_SECONDS` (default `300`), `SCHEDULER_DEDUPE_BUCKET_SECONDS` (default `60`); table `erik_scheduler_task`, statuses `pending/running/succeeded/failed/dead`, dead letters set `alert_flag`.
- Observability & monitoring: `LOG_LEVEL`/`LOG_FORMAT=text|json`/`LOG_REQUESTS`; `traceparent` parsing and `X-Trace-ID`; `/metrics` adds `aiis_build_info`, `aiis_process_start_time_seconds`, `aiis_job_run_state_total{status}`/`aiis_job_alert_total`, `aiis_pack_snapshot_total/bytes`, `aiis_runtime_audit_log_total`, `aiis_scheduler_last_run_timestamp_seconds`/`aiis_scheduler_last_finish_timestamp_seconds`; monitoring assets in `deploy/monitoring/alerts.yml` and `grafana-dashboard.json`.
- Security headers & secret references: Console/Admin API writes enforce Origin/Referer same-origin checks (cross-site 403 `CSRF_FAILED` with SameSite=Lax) and unified security headers (nosniff/X-Frame-Options/Referrer-Policy/Permissions-Policy/COOP/CSP, HSTS in production); `vault:/kms:/secret:` references fail closed with a warning when no resolver is configured (resolver integration tracked in P9-SEC-01); platform credentials support tenant-over-global runtime resolution (key conventions: DingTalk `app_key/app_secret`; Feishu `app_id/app_secret/app_token`; WeCom `corp_id/secret/callback_token/encoding_aes_key`) and build tenant-specific HTTP adapters in non-memory mode.
- Control-plane DB backup: `python -m app.cli db backup --output <path>` supports SQLite online backup and PostgreSQL `pg_dump --format=custom`; `db verify --input <path>` validates SQLite `integrity_check` or PostgreSQL `pg_restore --list`; scheduled control-plane backups are controlled by `CONTROL_PLANE_BACKUP_ENABLED` (default `false`, `true` in production compose), `CONTROL_PLANE_BACKUP_DIR` (falls back to `SNAPSHOT_DIR` or `data/control-plane-backups`) and `CONTROL_PLANE_BACKUP_RETENTION_DAYS` (default `30`), sharing the `maintenance:global` lock; Offsite copies can use `CONTROL_PLANE_BACKUP_OFFSITE_CMD` (run after each successful backup with `AIIS_BACKUP_FILE`/`AIIS_BACKUP_BACKEND`, result recorded in `control_plane_backup.offsite`); see `docs/runbooks/disaster-recovery.md` for DR/PITR/degradation steps.
- Business kill switches (all default `true`): `FEATURE_FORMS_ENABLED` (hosted forms & attachments), `FEATURE_DASHBOARDS_ENABLED` (dashboards), `FEATURE_AI_ENABLED` (AI Q&A / Agent), `FEATURE_CALLBACKS_ENABLED` (platform callbacks), `FEATURE_IMPORTS_ENABLED` (initial import), `FEATURE_COMPLIANCE_ENABLED` (data requests / backup restore APIs), `FEATURE_PACK_LIFECYCLE_ENABLED` (pack lifecycle writes), `FEATURE_WECOM_TEMPLATE_ENABLED` (WeCom template wizard), `FEATURE_NOTIFICATIONS_ENABLED` (notification delivery). Disabled HTTP entries return 503 `FEATURE_DISABLED`; `/healthz` exposes current `features` status; the notification switch pauses outbox delivery while keeping pending rows for catch-up.
- Retention cleanup: `RETENTION_ENABLED` (default `true`), `AUDIT_LOG_RETENTION_DAYS` (default `180`, 0 = keep), `JOB_RUN_RETENTION_DAYS` (default `90`, 0 = keep; removes terminal runs without alerts), `SESSION_RETENTION_DAYS` (default `0`, expired sessions only), `RETENTION_BATCH_SIZE` (default `5000`). The maintenance loop starts when backups or retention are enabled; backup failures do not block cleanup; `retention run` is also available manually (non-zero exit code on cleanup errors).
- Optional real notification channels (disabled by default, keeps simulated path): `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD_REF`, `SMTP_FROM`, `SMTP_STARTTLS`, `SMTP_USE_SSL`, `SMTP_TIMEOUT_SECONDS`, `SMS_API_URL`, `SMS_API_KEY_REF`, `SMS_SENDER`.
- Security and cache switches (optional): `REDIS_URL` (empty = in-process cache/limiter), `RATE_LIMIT_ENABLED`, `RATE_LIMIT_REQUESTS`, `RATE_LIMIT_WINDOW_SECONDS`, `RATE_LIMIT_AUTH_REQUESTS`, `RATE_LIMIT_AUTH_WINDOW_SECONDS`, `API_ENCRYPTION_ENABLED`, `API_ENCRYPTION_KEY` (AES-256-GCM payload encryption), `SNAPSHOT_ENCRYPTION_KEY` (snapshot encryption at rest), `CALLBACK_MAX_SKEW_SECONDS`, `PLATFORM_RATE_LIMIT_RPS`, `PLATFORM_RATE_LIMIT_BURST`, `PLATFORM_CIRCUIT_BREAKER_THRESHOLD` (default `5`), `PLATFORM_CIRCUIT_BREAKER_RECOVERY_SECONDS` (default `30`); platform HTTP gateways add a circuit breaker on top of token bucket/exponential backoff retries (open returns `PLATFORM_CIRCUIT_OPEN`, HTTP 503 + `Retry-After`).
- Automatic backup & restore: `BACKUP_ENABLED` (default `true`), `BACKUP_INTERVAL_SECONDS` (default `86400`, <=0 disables), `BACKUP_RETENTION_DAYS` (default `30` for pruning expired automatic tenant backups; 0 keeps forever), `SNAPSHOT_DIR` (default `data/snapshots`; Docker Compose mounts `api_data:/app/data` for persistence). `restore` automatically creates a pre-restore snapshot of current state (returned as `pre_restore_snapshot_id`); `tenant backup-all` / `tenant prune-snapshots` are available for manual batch backup/pruning; production startup logs a warning when `SNAPSHOT_ENCRYPTION_KEY` is empty.
- LLM cost governance: `LLM_MONTHLY_TOKEN_BUDGET` (default `0` unlimited), `LLM_MONTHLY_COST_BUDGET_USD` (default `0.0` unlimited); with a tenant scope, usage is persistently recorded per tenant UTC month in `erik_usage_event` with plan/subscription quota overrides taking precedence (survives restarts, shared across processes); over budget or suspended subscription returns `LLM_BUDGET_EXCEEDED`.
- Client and platform interface domains: `CLIENT_API_BASE_URL` (external domain or path prefix used by hosted H5/Web pages for API calls, attachment download links and OpenAPI servers; empty = same-origin relative paths; must be http(s) without credentials, query or fragment), `DINGTALK_API_BASE_URL` (default `https://api.dingtalk.com`), `FEISHU_API_BASE_URL` (default `https://open.feishu.cn`), `WECOM_API_BASE_URL` (default `https://qyapi.weixin.qq.com`); `CLIENT_CORS_ORIGINS` (comma-separated cross-origin client origins such as `https://app.example.com` for split client/API domain deployments; empty disables CORS; each origin must be an http(s) scheme://host[:port] without path); platform domains can target sandboxes/proxies, while `PLATFORM_CALLBACK_BASE` remains the callback URL prefix.
- Database pooling: `DB_POOL_SIZE` (default `5`), `DB_MAX_OVERFLOW` (default `10`), `DB_POOL_TIMEOUT` (default `30`), `DB_POOL_RECYCLE` (default `1800`), `DB_POOL_PRE_PING` (default `true`); PostgreSQL only, SQLite keeps defaults.
- Platform quota and inspection limits: `PLATFORM_TENANT_RATE_LIMIT_RPS`/`PLATFORM_TENANT_RATE_LIMIT_BURST`, `PLATFORM_GLOBAL_QUOTA_PER_MINUTE`/`PLATFORM_QUOTA_WINDOW_SECONDS`, `PLATFORM_QUOTA_OVERRIDES` (JSON overrides for `*`/platform/`platform:tenant`), `PLATFORM_MAX_PAGE_SIZE` (default `100`), `PLATFORM_MAX_INSPECT_PAGES` (default `20`); over-limit returns `PLATFORM_RATE_LIMITED` 429 with Retry-After or `PLATFORM_PAGE_LIMIT_REACHED`; shared circuit state uses Redis when `REDIS_URL` is configured, otherwise memory fallback.
- Billing & security operations: Console `/console/billing`, `/console/tasks`, `/console/diagnostics`; admin security APIs `/admin/api/v1/security/impersonation-grants` (create/start/revoke, default TTL 900s, max 3600s) and `/admin/api/v1/security/hosted-tokens/revoke`; Alembic 0007/0008 migrations.
- Enterprise login & audit retention: `MFA_CHALLENGE_TTL_SECONDS` (default `300`), `MFA_CHALLENGE_MAX_ATTEMPTS` (default `5`), `MFA_ISSUER`; `SNAPSHOT_RETENTION_DAYS` (default `0`), `AUDIT_ARCHIVE_DIR`, `AUDIT_ARCHIVE_RETENTION_DAYS` (default `0`); tenant policy/legal hold via `GET/PUT /admin/api/v1/tenants/{tenant_id}/retention-policy`; audit chain verification and external archives via `GET /admin/api/v1/compliance/audit-chain/verify`, `/admin/api/v1/compliance/audit-archives` and CLI `audit verify-chain|archive`.
- AI safety & SLO: `AI_SAFETY_ENABLED` (default `true`), `AI_SAFETY_STRICTNESS` (`standard|strict`), `AI_SAFETY_MAX_INPUT_CHARS` (default `16000`), `AI_SAFETY_MAX_OUTPUT_CHARS` (default `8000`); `SLO_ERROR_BUDGET_ENABLED` (default `true`), `SLO_WINDOW_SECONDS` (default `2592000`), `SLO_HTTP_AVAILABILITY_TARGET` (default `0.99`), `SLO_LATENCY_TARGET_MS` (default `1000`), `SLO_LATENCY_RATIO_TARGET` (default `0.95`), `SLO_SCHEDULER_SUCCESS_TARGET`/`SLO_SCHEDULER_DEAD_LETTER_TARGET`/`SLO_NOTIFICATION_DELIVERY_TARGET`/`SLO_BACKUP_SUCCESS_TARGET`, `ALERT_DEDUPE_WINDOW_SECONDS` (default `300`).
- Helm & blue-green release: `deploy/helm/ai-industry-saas/` chart and README; `python scripts/deploy_blue_green.py --dry-run` (health/metrics/smoke gates, switch, observation, automatic rollback, JSON audit report); `python scripts/rotate_secrets.py validate|plan` (read-only, no cluster access, never prints secrets).
- LLM switches: `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY` (or provider-specific env vars such as `DEEPSEEK_API_KEY`/`DASHSCOPE_API_KEY`/`ZHIPU_API_KEY`/`MOONSHOT_API_KEY`/`ARK_API_KEY`/`OPENAI_API_KEY`/`ANTHROPIC_API_KEY`/`GEMINI_API_KEY`/`AZURE_OPENAI_API_KEY`), `LLM_TIMEOUT_SECONDS`, `LLM_MAX_RETRIES`, `LLM_API_VERSION` (Azure default `2024-10-21`), `LLM_CONFIG_KEY` (console key encryption material; falls back to `API_ENCRYPTION_KEY`/`SECRET_KEY`). Config saved in Console `/console/llm` takes precedence over these env vars.
- Current implementation covers the P0-P4 core, all 14 industry pack definitions, three-platform adapters with real HTTP gateway inspection (core/optional section tolerance and on-demand records), P7-ADP-06 WeCom template import wizard, control-plane retention cleanup, business kill switches, production scheduler worker/lease heartbeat/CLI, runtime platform credential resolution, control-plane DB backup CLI/verify, Console account security/user management APIs and pages, persistent scheduler task queue (0005), runtime feature switch overrides (0006), notification channel health/replay and automation rule management, control-plane restore automation and backup catalog, LLM token/cost metrics and monthly budget guard, audit export with PII masking/compliance report, production fail-fast config/non-root image/Redis auth & persistence, JSON structured logs/traceparent/request latency metrics, platform gateway circuit breaker, scheduled control-plane backup, K8s deployment baseline/migration guard/CI security scans/SBOM/release pipeline, one-click installer install.sh (local/Docker), hosted message center/notification preferences/hosted approval APIs, offline P8 hardening, security hardening (inbound rate limiting, payload encryption, callback replay protection, snapshot encryption, cache-stampede protections, CSRF origin checks/security headers/fail-closed secrets) and 22 mainstream international/Chinese LLM providers with Console configuration (976+ tests incl. real PostgreSQL 16 / Redis integration, skipped per environment); real platform sandboxes, real LLM integration, P6/P7 per-pack acceptance, penetration/live performance and production deployment/training remain pending; see [`docs/运维手册.md`](docs/运维手册.md) for operations, backup restore and upgrade/switch drills. P9 production batch 3 delivered: SaaS billing/subscriptions/quotas, controlled impersonation/hosted token revocation and nonces, platform quotas/shared circuit breaker/incremental cursor, Console task center/diagnostics/basic i18n/mobile layout, adapter/notification/backup/scheduler/error metrics, and PostgreSQL 16 pooling/integration tests. P9 production batch 4 delivered: TOTP MFA/recovery codes and read-only `auditor` role, tenant retention policies/legal hold/audit hash chain/external archive, persistent tenant LLM budgets/content safety & injection guard/prompt versioning & evals, customer success lifecycle/health score/support diagnostics/dual-approval destruction, SLO/error budgets/backup-restore & fault drills/incident runbooks, Helm chart/blue-green deploy with auto-rollback/secret rotation tooling (Alembic 0001→0011 single chain). P9 production/commercial roadmap tasks (P9-A/B/C) are in section 11 of `docs/开发任务规划.md` on the dev branch.

## Project Pet · Leilei

<img src="assets/pet/en/leilei-onduty.svg" width="150" alt="Leilei on-duty form">

**Leilei** is the ai-industry-saas beaver: wearing a base-blue hard hat (hexagon emblem) with fourteen industry-pack cubes on the tool belt — steadying the universal base and plugging the fourteen packs on one by one. Five forms follow platform scenarios; twelve expressions follow your clicks. On the [project site](https://package.erik.xyz/ai-industry-saas/) it is the hero character, inline notes, the 404 inspector and the image-only back-to-top button (no text). The project keeps its own pet asset set (`assets/pet/zh/` and `assets/pet/en/`), separate from the site copy.

| On Duty `(⌐■_■)` | Packing `(＾▽＾)` | Switching `(・_・)?` | Inspecting `(⌐■_■)🔍` | Dozing `(-_-)zZ` |
|---|---|---|---|---|
| <img src="assets/pet/en/leilei-onduty.svg" width="80" alt="On Duty"> | <img src="assets/pet/en/leilei-packs.svg" width="80" alt="Packing"> | <img src="assets/pet/en/leilei-switch.svg" width="80" alt="Switching"> | <img src="assets/pet/en/leilei-agent.svg" width="80" alt="Inspecting"> | <img src="assets/pet/en/leilei-dozing.svg" width="80" alt="Dozing"> |
| Holding the universal base module, ready | Plugging 14 industry-pack cubes onto the base | Two-arrow card for controlled switch and upgrade | Headset and magnifier for dashboards and Q&A | Resting quietly off duty |

Twelve expressions (`assets/pet/zh/expressions/*.svg`, English version under `assets/pet/en/expressions/`): Smile, Joy, Cry, Depressed, Terrified, Angry, Coquettish, Cute, Pleasing, Knocking, Facepalm, Tongue Out. Each SVG carries its own emotion effects and looping motion and respects `prefers-reduced-motion`.

## Documentation

- [`docs/通用底座-项目规划与功能拆分.md`](docs/通用底座-项目规划与功能拆分.md): complete universal base plan (meta-model, B1-B20, pack spec & mechanisms, admin onboarding, controlled switch & upgrade, multi-platform adaptation, tool gateway S1-S10, acceptance checklist, phase-two extensions, poka-yoke GP1-GP15)
- `docs/行业包/02-纺织行业包.md`, `03-3C行业包.md`, `04-充电器行业包.md`, `05-照明灯具行业包.md`, `06-家具行业包.md`, `07-设计行业包.md`, `08-五金加工制造行业包.md`, `09-元器件行业包.md`, `10-手工品行业包.md`, `11-玩具制造行业包.md`, `12-包装行业包.md`, `13-医疗器械行业包.md`, `14-服装行业包.md`, `01-模具行业包.md`: full configuration for the 14 industry packs (mold listed last)
- [`docs/详细功能设计/`](docs/详细功能设计/): development-grade detailed design in 5 documents:
  - [`00-总体架构与平台适配.md`](docs/详细功能设计/00-总体架构与平台适配.md): service architecture, control/data plane boundary, adapter contracts, three-platform capability matrix & fallbacks, field mapping, request and event chains
  - [`01-数据模型与运行态存储.md`](docs/详细功能设计/01-数据模型与运行态存储.md): control-plane runtime table schema, data-plane table conventions, platform resource mapping, consistency and reconciliation
  - [`02-行业包引擎与选行业切换.md`](docs/详细功能设计/02-行业包引擎与选行业切换.md): manifest spec, pack registry/validation/publish, industry onboarding, same-pack upgrade, controlled switch, overrides
  - [`03-流程表单通知审批与工具网关.md`](docs/详细功能设计/03-流程表单通知审批与工具网关.md): forms and write gate, state machine, automations, notifications, approvals, tool gateway S1-S10, hosted pages and Console API
  - [`04-Agent看板安全测试与7个行业包配置开发.md`](docs/详细功能设计/04-Agent看板安全测试与7个行业包配置开发.md): Agent runtime, dashboards & queries, security & compliance, testing & acceptance, 7-pack configuration
- [`docs/运维手册.md`](docs/运维手册.md): deployment, monitoring, backup/restore, upgrade/switch/rollback drills and incident runbook (Chinese)
- P9 production/commercial task plan (real platforms/scheduler HA/observability/security/billing/LLM governance/business APIs/pack ecosystem): see section 11 of `docs/开发任务规划.md` on the dev branch
- Related repository: [`../ai-industry`](../ai-industry) (self-hosted edition: Laravel + Filament + Vue3 H5 + PostgreSQL)

## License

This project's code and documentation are open-sourced under [Apache-2.0](LICENSE).⁣​‌‌​‌​​​​‌‌‌​‌​​​‌‌‌​‌​​​‌‌‌​​​​​‌‌‌​​‌‌​​‌‌‌​‌​​​‌​‌‌‌‌​​‌​‌‌‌‌​‌‌​​‌​‌​‌‌‌​​‌​​‌‌​‌​​‌​‌‌​‌​‌‌​​‌​‌‌‌​​‌‌‌‌​​​​‌‌‌‌​​‌​‌‌‌‌​‌​⁣

- **Code comments**: core modules keep Chinese docstrings plus design/limit notes (e.g. `shortcut:` markers for known boundaries) for auditability, debugging and maintenance.
- **Code obfuscation**: `scripts/obfuscate_release.py` builds `dist/obfuscated` with comments/docstrings stripped, scope-aware local-variable renaming and bytecode-only `.pyc` output (plus optional `--pyarmor`); the source tree stays readable, testable and auditable.
- Repository contents such as `app/`, `packs/`, `docs/`, `tests/` and `alembic/` are licensed under Apache-2.0 unless otherwise noted.
- Third-party dependencies follow their respective licenses.
- The project pet "Leilei" asset set (`assets/pet/`) is original artwork for this project and is open-sourced with the project.
- **Commercial licensing**: for commercial licensing, enterprise customisation and SLA support, contact **erik@erik.xyz**.

> v2.12.0 (2027-01-02): fixes for the security/consistency/operations audit findings, covering automation `create_record` and saga rollback, platform callback table-ref rebuilding and retry semantics, approval submit authorization and serialized decisions, unified record-lock enforcement plus admin unlock, admin delete guard, audit coverage, Alembic 0014/0015 (console-user unique index and persistent idempotency), Compose/Helm/K8s default install and network policy fixes, monitoring alert fixes, offsite backup visibility, and hosted-form/console UX fixes; see `docs/实现进度.md` and the release page.
>
> v2.11.0 (2026-12-28): security and reliability audit hardening covering fail-closed callback verification, production config fail-fast, Alembic 0012 audit-chain uniqueness, migration Jobs, PostgreSQL client/PGPASSWORD, hosted form data scope, deletion protection, atomic quota/restore tokens and real-service CI/Release tests; see `docs/实现进度.md` and the release page.
