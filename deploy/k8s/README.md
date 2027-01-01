# Kubernetes 部署基线（ai-industry-saas）

本目录提供 `ai-industry-saas` 的生产部署基线清单（Deployment / Service / Ingress / ConfigMap / Secret 示例 / ServiceAccount / PVC / NetworkPolicy / PDB / HPA），使用 Kustomize 管理：

```bash
kubectl apply -k deploy/k8s
```

镜像与 `deploy/k8s/kustomization.yaml` 的 `images.newTag` 保持一致（默认 `2.12.0`，仓库 `ghcr.io/erikwang2013/ai-industry-saas`）。

## 部署前必须替换的项

1. **Secret（禁止提交真实值）**：`secret.example.yaml` 仅作字段示例，已从 `kustomization.yaml` 移除（不会被 `apply -k` 应用，避免覆盖真实 Secret）；`APP_ENV=production` 会 fail-fast 拒绝弱密钥/占位符/默认管理员密码。请用集群 Secret 管理方式创建真实 Secret：
   ```bash
   kubectl create namespace ai-industry-saas --dry-run=client -o yaml | kubectl apply -f -
   kubectl -n ai-industry-saas create secret generic ai-industry-saas-secrets \
     --from-literal=SECRET_KEY="$(openssl rand -hex 32)" \
     --from-literal=BOOTSTRAP_ADMIN_PASSWORD='<强密码，>=8 位且非纯数字>' \
     --from-literal=DATABASE_URL='postgresql+psycopg://aiis:<db-password>@postgres.ai-industry-saas.svc.cluster.local:5432/aiis' \
     --from-literal=SNAPSHOT_ENCRYPTION_KEY="$(openssl rand -hex 32)" \
     --from-literal=API_ENCRYPTION_KEY="$(openssl rand -hex 32)" \
     --dry-run=client -o yaml | kubectl apply -f -
   ```
   需要替换/确认的键：`SECRET_KEY`、`BOOTSTRAP_ADMIN_PASSWORD`、`DATABASE_URL`、`SNAPSHOT_ENCRYPTION_KEY`；按需设置 `API_ENCRYPTION_ENABLED=true` 与 `API_ENCRYPTION_KEY`、`REDIS_URL`、`LLM_API_KEY`/各平台凭据。
2. **外部依赖**：准备 PostgreSQL 16（`DATABASE_URL` 指向实际服务；若同命名空间部署，确保 Pod 标签符合 `networkpolicy.yaml` 的 `app.kubernetes.io/name: postgres`，或按需调整 NetworkPolicy 出站规则）。可选 Redis 同理；生产配置默认 `ADAPTER_MODE=dingtalk` 且拒绝 memory，需在 Secret 中提供平台凭据与回调密钥（`DINGTALK_CALLBACK_SECRET` / `FEISHU_CALLBACK_SECRET` / `WECOM_CALLBACK_TOKEN` / `WECOM_ENCODING_AES_KEY`）。
3. **域名与证书**：替换 `ingress.yaml` 中的 `aiis.example.com` 与 `cert-manager.io/cluster-issuer`，并在 ConfigMap 将 `PLATFORM_CALLBACK_BASE` 改为实际 HTTPS 域名。
4. **存储**：`pvc.yaml` 默认使用集群默认 StorageClass，多副本共享需其支持 `ReadWriteMany`（单副本可改 `ReadWriteOnce`，或把 Deployment 中 `data` 卷改为 `emptyDir` 并接受快照不持久化）。
5. **HPA**：依赖集群 metrics-server；未安装时从 `kustomization.yaml` 移除 `hpa.yaml`。当前 `minReplicas: 2`，PDB `minAvailable: 1`。
6. **NetworkPolicy**：按集群实际 Ingress 控制器/监控命名空间标签调整入站白名单；数据库为外部托管实例时调整出站 5432 规则。部分 CNI 会按 NetworkPolicy 拦截 kubelet 健康探针，此时需为节点网段放行 TCP 8000 或使用支持探针豁免的 CNI。

## 日志与调度

- `LOG_FORMAT=json` 输出 JSON 行日志（含 `request_id/method/path/status/duration_ms/event`），由容器运行时/日志采集器收集到 stdout/stderr；`LOG_LEVEL`、`LOG_REQUESTS` 可在 ConfigMap 调整。
- 调度 Worker 运行在 API 进程内：`SCHEDULER_ENABLED=true`、`SCHEDULER_INTERVAL_SECONDS=600`、`SCHEDULER_LOCK_TTL_SECONDS=1800`；多副本通过控制面数据库 `JobRunState` 全局锁 `scheduler:global` 与租约心跳防重复。自动备份/保留期维护循环使用 `maintenance:global` 锁，同样多副本安全。
- 配置变更：Kustomize 静态清单不会因 ConfigMap/Secret 变化自动滚动 Pod；修改 ConfigMap/Secret 后执行 `kubectl -n ai-industry-saas rollout restart deploy/ai-industry-saas` 让新环境变量生效。
- 健康检查：`/livez`（startup/liveness）与 `/healthz`（readiness，查库）；指标 `/metrics`（Prometheus 注解已配置，Ingress 通过 server-snippet 屏蔽外网 `/metrics`，由集群内 Prometheus 通过 Service 抓取）。生产环境应用自动下发 HSTS 安全响应头。

## 数据库迁移与回滚

发布前先校验迁移链（无副作用，只读 AST 解析）：

```bash
python scripts/migration_guard.py check
# 可选：校验期望 head，防止漏合并迁移
python scripts/migration_guard.py check --expected-head <revision>
```

迁移步骤：

```bash
# 1. 备份控制面数据库（PostgreSQL）
kubectl -n ai-industry-saas exec deploy/ai-industry-saas -- \
  python -m app.cli db backup --output /app/data/control-plane-backups/pre-release.dump

# 2. 在备份副本演练后，对生产执行 Alembic 迁移（单实例执行一次）
#    Job 的 template 不可变：升级时先删除旧 Job 再 apply；
#    migrate-job.yaml 中的镜像 tag 需与 kustomization.yaml 的 images.newTag 同步（它不经过 kustomize 替换）。
kubectl -n ai-industry-saas delete job ai-industry-saas-migrate --ignore-not-found
kubectl -n ai-industry-saas apply -f deploy/k8s/migrate-job.yaml
kubectl -n ai-industry-saas wait --for=condition=complete job/ai-industry-saas-migrate --timeout=300s

# 3. 验证并滚动发布新镜像（更新 kustomization.yaml images.newTag 后）
kubectl apply -k deploy/k8s
kubectl -n ai-industry-saas rollout status deploy/ai-industry-saas
```

回滚：

- 应用回滚：`kubectl -n ai-industry-saas rollout undo deploy/ai-industry-saas`（镜像回退到上一版本）。
- 迁移回滚：仅限已演练的回退窗口，`alembic downgrade <previous_head>`；若数据已不一致，停止写入并从步骤 1 的控制面备份恢复（`python -m app.cli db verify --input <path>` 校验后恢复）。
- 紧急止血：可在 ConfigMap 关闭对应 `FEATURE_*_ENABLED` 开关（如 `FEATURE_NOTIFICATIONS_ENABLED=false`、`FEATURE_AI_ENABLED=false`）并重启滚动更新，详见 `docs/运维手册.md`。

## v2.11.0 变更说明

- 新增 `migrate-job.yaml`（Alembic `upgrade head`，迁移链含 0012 审计链唯一序号）；`DB_AUTO_INIT=false`，生产启动不建表。
- 部署镜像升级至 `2.11.0`，startup/liveness 探针改 `/livez`，readiness 保持 `/healthz`；PVC 移除占位 StorageClass。
- 生产拒绝 `REPLACE_ME_*` 占位符与 `ADAPTER_MODE=memory`；ConfigMap 设置代理信任与 1 跳 XFF；Ingress 屏蔽 `/metrics`。

## v2.12.0 变更说明

- 静态清单镜像升级至 `2.12.0`；ConfigMap 增加 `CONTROL_PLANE_BACKUP_OFFSITE_CMD`；NetworkPolicy 放行 SMTP 587/465 出站。
- 迁移 head 到 `0015`（0013 记录锁、0014 账号唯一索引、0015 持久幂等记录）；`migrate-job.yaml` 镜像标签与 deployment 同步。
- 默认单副本/RWO 说明与 Helm Chart 对齐；多副本共享附件/快照仍需 RWX PVC。
