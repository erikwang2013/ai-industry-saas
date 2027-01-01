# ai-industry-saas Helm Chart

生产级 Helm Chart，用于部署 `ai-industry-saas` 控制面（API、进程内调度 Worker、Console、自动备份与保留期维护）。

安全基线（`values.yaml` 默认值与 `values.schema.json` 强制）：

- Pod/容器非 root（`runAsNonRoot: true`，UID/GID 1000）、`seccompProfile: RuntimeDefault`
- `readOnlyRootFilesystem: true`、`allowPrivilegeEscalation: false`、`privileged: false`、`capabilities.drop: [ALL]`
- `automountServiceAccountToken: false`
- `startupProbe` / `livenessProbe` 指向 `/livez`（不查库），`readinessProbe` 指向 `/healthz`（查库）
- CPU/内存 requests 与 limits、`terminationGracePeriodSeconds: 30`
- Ingress 默认 TLS + HTTPS 强制跳转（`cert-manager.io/cluster-issuer` 可改），并用 server-snippet 屏蔽外网 `/metrics`
- NetworkPolicy（入站仅 Ingress 控制器/监控命名空间，出站仅 DNS、同命名空间 PostgreSQL/Redis 与外部 HTTPS）、PodDisruptionBudget、HPA（autoscaling/v2）
- Secret 仅引用现有 Secret 或渲染占位符（`REPLACE_ME_*`），不包含任何真实密钥

## 目录结构

```text
deploy/helm/ai-industry-saas/
├── Chart.yaml
├── values.yaml
├── values.schema.json
├── README.md
└── templates/
    ├── _helpers.tpl
    ├── deployment.yaml
    ├── migrate-job.yaml      # pre-install/pre-upgrade Alembic 迁移 Job
    ├── service.yaml
    ├── ingress.yaml
    ├── configmap.yaml
    ├── secret.yaml            # 仅 secret.create=true 时渲染
    ├── serviceaccount.yaml
    ├── pvc.yaml
    ├── networkpolicy.yaml
    ├── networkpolicy-dependencies.yaml
    ├── pdb.yaml
    ├── hpa.yaml
    ├── postgres.yaml          # 仅 database.builtin.enabled=true
    ├── redis.yaml             # 仅 redis.builtin.enabled=true
    └── NOTES.txt
```

## 前置条件

- Kubernetes >= 1.27，Helm 3
- Ingress Controller（默认假设 `nginx`，`ingress.className` 可改）
- 可选：`cert-manager`（默认注解 `cert-manager.io/cluster-issuer: letsencrypt-prod`）
- 可选：`metrics-server`（启用 HPA 时需要，默认 `autoscaling.enabled=false`）
- 存储：默认单副本 + `ReadWriteOnce` 10Gi PVC + `Recreate` 策略 + 关闭 HPA/PDB，适配多数集群默认 StorageClass。若要启用多副本/`autoscaling.enabled=true`/`replicaCount>1`，请改用支持 `ReadWriteMany` 的 StorageClass（`persistence.accessModes: [ReadWriteMany]`）或提供 `persistence.existingClaim`，并相应启用 PDB/滚动更新；不需要持久化快照时设 `persistence.enabled=false`（回退 `emptyDir`）。

## 安装

1. 创建命名空间与 Secret（禁止把真实密钥写入 values 并提交）。Secret 键与 `docker-compose.yml` 变量对齐：

   | 键 | 必需性 | 说明 |
   | --- | --- | --- |
   | `SECRET_KEY` | 必需 | 至少 16 位非默认强随机值；签发托管表单/QA 令牌 |
   | `BOOTSTRAP_ADMIN_PASSWORD` | 必需 | >=8 位、非默认、非纯数字；首次启动引导管理员 |
   | `DATABASE_URL` | 外部 PostgreSQL 时必需 | `postgresql+psycopg://aiis:<password>@<host>:5432/aiis` |
   | `SNAPSHOT_ENCRYPTION_KEY` | 自动备份开启时必需 | 租户快照落盘 AES-GCM 加密密钥 |
   | `API_ENCRYPTION_KEY` | `API_ENCRYPTION_ENABLED=true` 时必需 | API 载荷信封加密密钥 |
   | `REDIS_URL` | 可选 | 留空使用进程内缓存/限流后端 |
   | `LLM_API_KEY` / 平台凭据 | 按需 | 支持 `env:NAME` 引用 |
   | `POSTGRES_PASSWORD` | `database.builtin.enabled=true` 时必需 | 内置 PostgreSQL StatefulSet 密码；Deployment 据此拼装 `DATABASE_URL` |
   | `REDIS_PASSWORD` | `redis.builtin.enabled=true` 时必需 | 内置 Redis StatefulSet 密码；Deployment 据此拼装 `REDIS_URL` |
   | `DINGTALK_CALLBACK_SECRET` / `FEISHU_CALLBACK_SECRET` / `WECOM_CALLBACK_TOKEN` / `WECOM_ENCODING_AES_KEY` | 接入平台回调时必需 | 平台回调验签密钥；缺失时回调 fail-closed |

   ```bash
   kubectl create namespace ai-industry-saas
   kubectl -n ai-industry-saas create secret generic ai-industry-saas-secrets \
     --from-literal=SECRET_KEY="$(openssl rand -hex 32)" \
     --from-literal=BOOTSTRAP_ADMIN_PASSWORD='<strong-password>' \
     --from-literal=DATABASE_URL='postgresql+psycopg://aiis:<db-password>@<db-host>:5432/aiis' \
     --from-literal=SNAPSHOT_ENCRYPTION_KEY="$(openssl rand -hex 32)" \
     --dry-run=client -o yaml | kubectl apply -f -
   ```

   也可使用 External Secrets / Sealed Secrets 管理，并通过 `secret.existingSecret` 指向现有 Secret。仅演练时可 `secret.create=true`（渲染 `values.secret.stringData` 中的 `REPLACE_ME_*` 占位符，生产禁止）。

2. 安装：

   ```bash
   helm install ai-industry-saas deploy/helm/ai-industry-saas \
     -n ai-industry-saas --create-namespace \
     --set ingress.hosts[0].host=aiis.example.com \
     --set ingress.tls[0].hosts[0]=aiis.example.com \
     --set config.PLATFORM_CALLBACK_BASE=https://aiis.example.com
   ```

   证书签发者、镜像版本/摘要、自定义域名与路径按环境覆盖：

   ```yaml
   # values-prod.yaml
   image:
     repository: ghcr.io/erikwang2013/ai-industry-saas
     tag: "2.12.0"
     digest: "sha256:<64-hex>"     # 设置后优先于 tag
   ingress:
     enabled: true
     className: nginx
     annotations:
       cert-manager.io/cluster-issuer: letsencrypt-prod
     hosts:
       - host: aiis.example.com
         paths:
           - path: /
             pathType: Prefix
     tls:
       - secretName: ai-industry-saas-tls
         hosts: [aiis.example.com]
   secret:
     existingSecret: ai-industry-saas-secrets
   config:
     PLATFORM_CALLBACK_BASE: "https://aiis.example.com"
   ```

   ```bash
   helm install ai-industry-saas deploy/helm/ai-industry-saas \
     -n ai-industry-saas --create-namespace -f values-prod.yaml
   ```

## 外部托管 PostgreSQL/Redis 与内置依赖

默认 `database.builtin.enabled=false`、`redis.builtin.enabled=false`：使用外部托管实例，由 Secret 中的 `DATABASE_URL` / `REDIS_URL` 配置。默认 egress 只放行同命名空间中带 `app.kubernetes.io/name=postgres|redis` 标签的 Pod 以及公网 HTTPS 443；**外部托管数据库（如 10.x 网段的 RDS/ElastiCache）必须显式放行**：设置 `networkPolicy.databaseCidr` / `networkPolicy.redisCidr`（例如 `10.20.0.0/16`）或使用 `networkPolicy.extraEgress` 自定义 `ipBlock` + TCP 5432/6379 规则，否则迁移 Job 与 API 无法连接。

需要自包含演示/小规模部署时启用内置依赖：

```bash
helm upgrade --install ai-industry-saas deploy/helm/ai-industry-saas -n ai-industry-saas \
  --set database.builtin.enabled=true \
  --set redis.builtin.enabled=true \
  --set secret.existingSecret=ai-industry-saas-secrets
```

此时 Secret 必须额外提供 `POSTGRES_PASSWORD` 与 `REDIS_PASSWORD`；Deployment 会通过 `env` 覆盖 `DATABASE_URL` / `REDIS_URL` 指向内置 Service（`<fullname>-postgres:5432`、`<fullname>-redis:6379`）。内置 StatefulSet 为单副本、非高可用，仅用 `ReadWriteOnce` 卷并带独立 NetworkPolicy（仅允许本 Release API Pod 入站）。生产高可用仍推荐托管 PostgreSQL/Redis。

## 配置要点

| 值 | 默认 | 说明 |
| --- | --- | --- |
| `replicaCount` | `1` | `autoscaling.enabled=false` 时生效；HPA 开启时不写死 `replicas` |
| `image.digest` | `""` | 设置 `sha256:<64 hex>` 后镜像使用 `repo@digest` |
| `config` | 见 `values.yaml` | 非敏感环境变量（`APP_ENV=production`、`LOG_FORMAT=json`、`SCHEDULER_*`、`BACKUP_*`、`CONTROL_PLANE_BACKUP_*`、`RETENTION_*`、`RATE_LIMIT_*` 等） |
| `secret.existingSecret` | `""` | 空则引用 `<fullname>-secrets`；与 `secret.create=true` 互斥 |
| `probes.*` | startup/liveness `/livez`，readiness `/healthz` | 探针路径与参数可调 |
| `persistence.*` | RWO 10Gi | 多副本/HA 请使用 RWX StorageClass 或 `existingClaim` |
| `networkPolicy.*` | 开启 | 入站命名空间白名单、DNS/PostgreSQL/Redis/HTTPS 出站开关与 `extraEgress` |
| `podDisruptionBudget.minAvailable` | `1`（默认关闭） | 多副本时建议启用 `policy/v1` PDB |
| `autoscaling.*` | 默认关闭；启用时 2-6 副本，CPU 70% | `autoscaling/v2`，需配套 RWX 共享存储 |
| `strategy` | `Recreate` | RWO 卷单副本安全；RWX 多副本可改为 RollingUpdate `maxUnavailable: 0` `maxSurge: 1` |

调度 Worker 运行在 API 进程内，多副本通过数据库全局锁 `scheduler:global` 与 `maintenance:global` 防重复，因此 HPA 扩容/多副本安全。日志输出到 stdout/stderr（JSON 行），指标 `/metrics` 已通过 Pod 注解供 Prometheus 抓取。

## 升级

```bash
# 1. 发布前校验迁移链（只读 AST 检查）
python scripts/migration_guard.py check

# 2. 备份控制面数据库（PostgreSQL）
kubectl -n ai-industry-saas exec deploy/ai-industry-saas -- \
  python -m app.cli db backup --output /app/data/control-plane-backups/pre-release.dump

# 3. v2.11.0 起 pre-upgrade Job 自动执行 alembic upgrade head（v2.12.0 迁移 head 0015：0013 记录锁 / 0014 账号唯一索引 / 0015 持久幂等）；
#    如使用旧版本 Chart 或手动升级，可执行一次：
kubectl -n ai-industry-saas exec deploy/ai-industry-saas -- alembic upgrade head

# 4. 升级 Chart（建议固定 image.digest）
helm upgrade ai-industry-saas deploy/helm/ai-industry-saas \
  -n ai-industry-saas -f values-prod.yaml
kubectl -n ai-industry-saas rollout status deploy/ai-industry-saas
curl -fsS https://aiis.example.com/livez
```

## 回滚

- Chart 级回滚：`helm rollback ai-industry-saas <revision> -n ai-industry-saas`（回退镜像/Template 到上一版本）。
- Kubernetes 滚动回滚：`kubectl -n ai-industry-saas rollout undo deploy/ai-industry-saas`。
- 数据库迁移回滚仅限已演练窗口：`alembic downgrade <previous_head>`；若数据已不一致，停止写入并用步骤 2 的控制面备份校验后恢复（`python -m app.cli db verify --input <path>`）。
- 紧急止血：ConfigMap 关闭业务开关（如 `FEATURE_NOTIFICATIONS_ENABLED=false`、`FEATURE_AI_ENABLED=false`）后滚动重启。

## 蓝绿发布与自动回滚

`scripts/deploy_blue_green.py` 面向蓝色/绿色双槽部署：Service `<service>` 通过标签 `aiis.io/color`（可用 `--color-key` 覆盖）选择 `blue`/`green`；两个 Deployment 命名为 `<service>-blue` / `<service>-green`，容器名 `api`。

```bash
# 演练：不访问集群、不发健康请求，输出完整计划与报告
python scripts/deploy_blue_green.py --dry-run \
  --namespace ai-industry-saas --service ai-industry-saas \
  --image ghcr.io/erikwang2013/ai-industry-saas --tag 2.9.1 \
  --current-color blue --health-url http://ai-industry-saas-green.ai-industry-saas.svc:8000 \
  --service-url https://aiis.example.com \
  --report .deploy-reports/bluegreen-dryrun.json

# 正式发布：更新目标槽镜像（缺失时从当前槽克隆 Deployment）→ 等待 rollout/健康检查
# → 切换 Service selector → 观察错误率/健康 → 失败自动回滚到原颜色并保留报告
python scripts/deploy_blue_green.py \
  --namespace ai-industry-saas --service ai-industry-saas \
  --image ghcr.io/erikwang2013/ai-industry-saas --tag 2.9.1 \
  --health-url http://ai-industry-saas-green.ai-industry-saas.svc:8000 \
  --service-url https://aiis.example.com \
  --smoke-path /console/login \
  --timeout 300 --observe-seconds 30 --max-error-rate 0.05 \
  --report .deploy-reports/bluegreen-2.9.1.json
```

要点：

- 颜色解析：默认读取 Service selector 的 `aiis.io/color`；`--color` 缺省取另一颜色；`--rollback-color` 缺省为原颜色，`--rollback-image` 可选指定回滚镜像。
- 健康检查：目标颜色 `GET /healthz`（`200` 且 JSON `status=ok`）、`GET /metrics`（`aiis_up == 1` 且 `aiis_http_errors_total / aiis_http_requests_total <= --max-error-rate`）、可选 `--smoke-path`（2xx）。`--health-url` 应为目标颜色独立地址（临时 Service/port-forward）；`--service-url` 为切换后对外地址，缺省复用 `--health-url`。
- 失败处理：任何阶段失败（慢启动超时、健康检查/指标失败、切换后观察错误率过高）都会把 Service selector 还原到回滚颜色，记录每步证据（HTTP 状态、指标值、kubectl 输出摘要）到 JSON 报告并返回非零退出码。
- 脚本不依赖第三方库；`--kubectl` 可指向自定义 kubectl 路径。旧的蓝色槽保持运行以便快速回切，待新版本稳定后再按需缩容/清理。

## 密钥轮换（零/低停机）

`scripts/rotate_secrets.py` 只做安全校验与轮换计划，不连接集群、不修改生产 Secret、不打印密钥值：

```bash
# 1. 校验现有配置（读取进程环境变量或 --env-file；只输出状态/长度，不输出值）
python scripts/rotate_secrets.py validate --env-file .env

# 2. 生成轮换计划与 Kubernetes Secret patch dry-run 命令（值以 <REDACTED-NEW-VALUE> 占位）
python scripts/rotate_secrets.py plan \
  --namespace ai-industry-saas --secret ai-industry-saas-secrets \
  --key SECRET_KEY --key SNAPSHOT_ENCRYPTION_KEY --json
```

低停机轮换步骤：

1. **备份旧密钥**到离线密钥库（只记录键名与版本，禁止写入日志/工单/Git）；保留旧版本用于回滚与旧数据恢复。
2. 运行 `rotate_secrets.py plan` 审查兼容性提示与 dry-run patch 命令；用 `kubectl patch secret ... --dry-run=server` 验证 RBAC/格式（真实值仅在受控终端注入，避免 shell 历史泄露）。
3. 在低峰窗口 patch Secret；执行 `kubectl -n <ns> rollout restart deployment/<name>` 触发滚动更新（`maxUnavailable: 0`，低停机），等待 `kubectl rollout status` 与 `/healthz` 正常。
4. 验证 `/metrics`、关键业务接口与登录/表单流程；失败则用旧密钥回滚 Secret 并再次滚动重启。

各密钥兼容性要点：

- **`SECRET_KEY`**：用于签发托管表单/QA 令牌（HMAC）以及 `API_ENCRYPTION_ENABLED=true` 且未单独设置 `API_ENCRYPTION_KEY` 时的载荷加密回退密钥；Console 会话令牌存于数据库，不依赖 `SECRET_KEY` 签名。没有双密钥并行校验：滚动期间旧 Pod 签发的在途表单/QA 令牌在新 Pod 上会校验失败，需重新获取；建议低峰窗口执行。
- **`SNAPSHOT_ENCRYPTION_KEY`**：租户快照文件 AES-GCM（`AIISGCM1` 前缀）落盘加密。轮换后旧密钥加密的快照无法用新密钥解密，必须保留旧密钥直到旧快照过期清理或完成重加密（用旧密钥环境导出/恢复后再以新密钥重新备份），并在销毁旧密钥前完成恢复演练。
- **`API_ENCRYPTION_KEY`**：API 请求/响应信封加密（`X-Payload-Encryption`），密文仅存在于在途请求，不落盘；轮换时客户端与服务端需在同一窗口切换密钥，否则返回解密/校验错误。
- **`BOOTSTRAP_ADMIN_PASSWORD`**：仅首次空库引导管理员时使用；已初始化后修改该值不影响现有管理员密码（请在 Console 内修改用户密码）。

## 验证

```bash
helm lint deploy/helm/ai-industry-saas
helm template ai-industry-saas deploy/helm/ai-industry-saas >/tmp/rendered.yaml
helm template ai-industry-saas deploy/helm/ai-industry-saas \
  --set database.builtin.enabled=true --set redis.builtin.enabled=true \
  --set ingress.hosts[0].host=console.example.com \
  --set ingress.tls[0].hosts[0]=console.example.com >/tmp/rendered-builtin.yaml
pytest -q tests/test_helm_and_release.py tests/test_helm_render.py \
  tests/test_blue_green_deploy.py tests/test_secret_rotation.py
```

无 `helm` 环境时，`tests/test_helm_and_release.py` 仍执行结构/默认值/Schema/模板静态校验，`tests/test_blue_green_deploy.py` 与 `tests/test_secret_rotation.py` 通过伪 kubectl 与本地 HTTP 服务完整覆盖蓝绿发布/自动回滚与密钥轮换计划；`tests/test_helm_render.py` 在检测到 `helm` 可执行文件（或 `HELM_BIN`）时额外执行 `helm lint` 与 `helm template` 渲染校验（含 `values.schema.json` 拒绝不安全配置的断言），否则自动跳过。

## v2.11.0 变更说明

- 生产默认拒绝 `REPLACE_ME_*` 占位符与 `ADAPTER_MODE=memory`；ConfigMap 默认 `DB_AUTO_INIT=false`，由 `migrate-job.yaml` 在 pre-install/pre-upgrade 执行 `alembic upgrade head`。
- 启动/存活探针使用 `/livez`，就绪探针使用 `/healthz`；Ingress 默认屏蔽 `/metrics` 外网访问。
- `config.RATE_LIMIT_TRUST_FORWARDED_FOR=true` 与 `RATE_LIMIT_TRUSTED_PROXY_HOPS=1` 使 ingress 后按真实客户端 IP 限流。

## v2.12.0 变更说明

- 默认部署可在常见 RWO 默认 StorageClass 集群直接安装：`replicaCount=1`、`persistence.accessModes=[ReadWriteOnce]`、`strategy=Recreate`、`autoscaling.enabled=false`、`podDisruptionBudget.enabled=false`；启用多副本/HPA/PDB 时请改为 `ReadWriteMany` StorageClass 或 `existingClaim` 并调整策略。
- `migrate-job.yaml` Pod 标签与依赖 NetworkPolicy 放行 `api` 与 `migrate`；应用启动在迁移未完成时告警并等待 readiness（不 CrashLoop）。
- 内置 Redis 密码改为启动时写入 `/tmp/redis.conf`，不再出现在命令行参数；探针使用 `REDISCLI_AUTH` 环境变量。
- NetworkPolicy 默认放行 SMTP 587/465 出站；新增 `config.CONTROL_PLANE_BACKUP_OFFSITE_CMD`；镜像 tag/Chart/appVersion 升至 `2.12.0`，迁移 head 到 `0015`。
