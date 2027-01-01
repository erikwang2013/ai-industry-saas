#!/usr/bin/env bash
# ai-industry-saas 一键安装脚本（Linux / macOS / WSL）
set -euo pipefail

REPO_URL="${AIIS_REPO_URL:-https://github.com/erikwang2013/ai-industry-saas.git}"
DEFAULT_DIR="${AIIS_INSTALL_DIR:-$HOME/ai-industry-saas}"
INSTALL_DIR="$DEFAULT_DIR"
HOST="127.0.0.1"
PORT="8000"
MODE="local"
START="yes"
FOREGROUND="no"
DRY_RUN="no"
BRANCH="${AIIS_BRANCH:-main}"
PROJECT_ROOT=""
CREATED_ENV="no"
ADMIN_USER="admin"
ADMIN_PASSWORD=""

usage() {
  cat <<'EOF'
ai-industry-saas 一键安装脚本

用法：
  curl -fsSL https://raw.githubusercontent.com/erikwang2013/ai-industry-saas/main/install.sh | bash
  ./install.sh [选项]

选项：
  --dir <path>       安装目录（默认：$HOME/ai-industry-saas；在仓库内执行时使用当前仓库）
  --port <port>      服务端口（默认：8000；Docker 模式通过 API_PORT 映射）
  --host <host>      监听地址（默认：127.0.0.1；Docker 模式写入 API_BIND 绑定，公网暴露请配 HTTPS 反代）
  --local            本地模式：SQLite + Python 虚拟环境（默认）
  --docker           Docker Compose 模式：PostgreSQL 16 + Redis + API（生产配置）
  --no-start         本地模式完成安装与迁移，Docker 模式仅构建镜像；均不启动服务
  --foreground       本地模式前台启动服务（默认后台启动并等待 /healthz）
  --dry-run          只打印安装计划与环境变量检查，不改动文件、不启动服务
  --branch <name>    克隆仓库使用的分支（默认：main）
  -h, --help         显示帮助

本地模式会：
  1. 生成 .env（强随机 SECRET_KEY / 管理员初始密码 / SNAPSHOT_ENCRYPTION_KEY，权限 600）
  2. 创建 .venv 并安装 requirements.txt（优先 uv，其次 Python 3.12 venv）
  3. 运行 scripts/migration_guard.py check 与 alembic upgrade head
  4. 后台启动服务并等待 /healthz，打印 Console 地址与管理员初始密码

Docker 模式会：
  1. 生成 .env（POSTGRES_PASSWORD / REDIS_PASSWORD / SECRET_KEY / 管理员密码 / SNAPSHOT_ENCRYPTION_KEY）
  2. 执行 docker compose up -d --build
  3. 等待 /healthz，打印 Console 地址与管理员初始密码

环境变量覆盖：AIIS_INSTALL_DIR、AIIS_REPO_URL、AIIS_BRANCH、AIIS_ADMIN_USERNAME、AIIS_ADMIN_PASSWORD、AIIS_PYTHON
EOF
}

log() { printf '[ai-industry-saas] %s\n' "$*"; }
die() { printf '[ai-industry-saas] 错误：%s\n' "$*" >&2; exit 1; }

need_value() {
  [ "$#" -ge 2 ] && [ -n "${2:-}" ] || die "选项 $1 需要参数"
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dir) need_value "$@"; INSTALL_DIR="$2"; shift 2 ;;
    --port) need_value "$@"; PORT="$2"; shift 2 ;;
    --host) need_value "$@"; HOST="$2"; shift 2 ;;
    --branch) need_value "$@"; BRANCH="$2"; shift 2 ;;
    --local) MODE="local"; shift ;;
    --docker) MODE="docker"; shift ;;
    --no-start) START="no"; shift ;;
    --foreground) FOREGROUND="yes"; shift ;;
    --dry-run) DRY_RUN="yes"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知选项：$1（使用 --help 查看帮助）" ;;
  esac
done

case "$PORT" in
  ''|*[!0-9]*) die "端口必须是数字：$PORT" ;;
esac
[ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] || die "端口超出范围：$PORT"
[ "$MODE" = "local" ] || [ "$MODE" = "docker" ] || die "未知安装模式：$MODE"

is_project_dir() {
  [ -f "$1/app/main.py" ] && [ -f "$1/alembic.ini" ]
}

if is_project_dir "$PWD"; then
  PROJECT_ROOT="$PWD"
else
  SCRIPT_DIR=""
  if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  fi
  if [ -n "$SCRIPT_DIR" ] && is_project_dir "$SCRIPT_DIR"; then
    PROJECT_ROOT="$SCRIPT_DIR"
  elif [ "$DRY_RUN" = "yes" ]; then
    PROJECT_ROOT="$INSTALL_DIR"
  elif [ -d "$INSTALL_DIR" ] && is_project_dir "$INSTALL_DIR"; then
    PROJECT_ROOT="$INSTALL_DIR"
  else
    command -v git >/dev/null 2>&1 || die "未找到 git，请先安装 git 或使用 --docker（仍需 Docker）"
    if [ -e "$INSTALL_DIR" ] && [ ! -d "$INSTALL_DIR" ]; then
      die "安装路径已存在且不是目录：$INSTALL_DIR"
    fi
    if [ -d "$INSTALL_DIR" ] && [ -n "$(ls -A "$INSTALL_DIR" 2>/dev/null || true)" ]; then
      die "安装目录非空且不是 ai-industry-saas 仓库：$INSTALL_DIR"
    fi
    log "克隆仓库 $REPO_URL（分支 $BRANCH）到 $INSTALL_DIR"
    git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$INSTALL_DIR"
    PROJECT_ROOT="$INSTALL_DIR"
  fi
fi

gen_secret() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 24
  else
    head -c 48 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

env_value() {
  local key="$1"
  [ -f .env ] || return 0
  grep -E "^${key}=" .env | tail -n 1 | cut -d= -f2- || true
}

print_summary() {
  local display_host="$HOST"
  [ "$display_host" = "0.0.0.0" ] && display_host="127.0.0.1"
  log "Console 登录：http://${display_host}:${PORT}/console/login"
  log "健康检查：http://${display_host}:${PORT}/healthz"
  if [ -n "$ADMIN_PASSWORD" ]; then
    log "管理员账号：${ADMIN_USER} / ${ADMIN_PASSWORD}（请登录后立即修改）"
  else
    log "管理员账号：请查看 .env 中 BOOTSTRAP_ADMIN_USERNAME / BOOTSTRAP_ADMIN_PASSWORD"
  fi
}

write_local_env() {
  if [ -f .env ]; then
    log "检测到已有 .env，保留现有配置（如需重置请先备份并删除 .env）"
    ADMIN_USER="$(env_value BOOTSTRAP_ADMIN_USERNAME)"; ADMIN_USER="${ADMIN_USER:-admin}"
    ADMIN_PASSWORD="$(env_value BOOTSTRAP_ADMIN_PASSWORD)"
    return 0
  fi
  ADMIN_USER="${AIIS_ADMIN_USERNAME:-admin}"
  ADMIN_PASSWORD="${AIIS_ADMIN_PASSWORD:-Admin@$(gen_secret | tr -dc 'A-Za-z0-9' | cut -c1-12)}"
  local secret_key snapshot_key
  secret_key="$(gen_secret)"
  snapshot_key="$(gen_secret)"
  umask 077
  cat > .env <<EOF
# Generated by install.sh (local mode)
APP_ENV=development
ADAPTER_MODE=memory
DATABASE_URL=sqlite:///./data/runtime.db
SECRET_KEY=${secret_key}
BOOTSTRAP_ADMIN_USERNAME=${ADMIN_USER}
BOOTSTRAP_ADMIN_PASSWORD=${ADMIN_PASSWORD}
SNAPSHOT_ENCRYPTION_KEY=${snapshot_key}
LOG_LEVEL=INFO
LOG_FORMAT=text
LOG_REQUESTS=true
CONTROL_PLANE_BACKUP_ENABLED=true
CONTROL_PLANE_BACKUP_DIR=./data/control-plane-backups
CONTROL_PLANE_BACKUP_RETENTION_DAYS=30
EOF
  chmod 600 .env
  CREATED_ENV="yes"
  log "已生成 .env（权限 600）"
}

write_docker_env() {
  if [ -f .env ]; then
    log "检测到已有 .env，保留现有配置"
    ADMIN_USER="$(env_value BOOTSTRAP_ADMIN_USERNAME)"; ADMIN_USER="${ADMIN_USER:-admin}"
    ADMIN_PASSWORD="$(env_value BOOTSTRAP_ADMIN_PASSWORD)"
    local key
    for key in POSTGRES_PASSWORD REDIS_PASSWORD SECRET_KEY BOOTSTRAP_ADMIN_PASSWORD SNAPSHOT_ENCRYPTION_KEY; do
      [ -n "$(env_value "$key")" ] || die "Docker 模式要求 .env 已配置 ${key}；请先备份并删除旧 .env 后重试"
    done
    return 0
  fi
  ADMIN_USER="${AIIS_ADMIN_USERNAME:-admin}"
  ADMIN_PASSWORD="${AIIS_ADMIN_PASSWORD:-Admin@$(gen_secret | tr -dc 'A-Za-z0-9' | cut -c1-12)}"
  local secret_key snapshot_key postgres_password redis_password
  secret_key="$(gen_secret)"
  snapshot_key="$(gen_secret)"
  postgres_password="$(gen_secret)"
  redis_password="$(gen_secret)"
  umask 077
  cat > .env <<EOF
# Generated by install.sh (docker mode)
APP_ENV=production
API_PORT=${PORT}
API_BIND=${HOST}
ADAPTER_MODE=dingtalk
SECRET_KEY=${secret_key}
BOOTSTRAP_ADMIN_USERNAME=${ADMIN_USER}
BOOTSTRAP_ADMIN_PASSWORD=${ADMIN_PASSWORD}
SNAPSHOT_ENCRYPTION_KEY=${snapshot_key}
POSTGRES_PASSWORD=${postgres_password}
REDIS_PASSWORD=${redis_password}
LOG_LEVEL=INFO
LOG_FORMAT=json
LOG_REQUESTS=true
CONTROL_PLANE_BACKUP_ENABLED=true
CONTROL_PLANE_BACKUP_DIR=/app/data/control-plane-backups
CONTROL_PLANE_BACKUP_RETENTION_DAYS=30
EOF
  chmod 600 .env
  CREATED_ENV="yes"
  log "已生成 Docker 部署 .env（权限 600）"
}

if [ "$DRY_RUN" = "yes" ]; then
  log "演练模式（--dry-run）：不改动文件、不安装、不启动服务"
  log "仓库目录：$PROJECT_ROOT"
  log "安装模式：$MODE；监听：$HOST:$PORT；启动：$START；前台：$FOREGROUND"
  if [ "$MODE" = "local" ]; then
    log "将执行：生成/复用 .env → 创建 .venv 并安装 requirements.txt → migration_guard.py check → alembic upgrade head → app.cli serve"
  else
    log "将执行：生成/校验 .env（含强随机密钥）→ docker compose up -d --build → 等待 /healthz"
  fi
  exit 0
fi

cd "$PROJECT_ROOT"
mkdir -p data

if [ "$MODE" = "docker" ]; then
  command -v docker >/dev/null 2>&1 || die "未找到 docker；请安装 Docker 或使用 --local 本地模式"
  docker compose version >/dev/null 2>&1 || die "未找到 docker compose 插件；请升级 Docker 或使用 --local"
  write_docker_env
  if [ "$START" = "no" ]; then
    log "构建 Docker 镜像（--no-start：不启动服务）..."
    docker compose build
    log "镜像构建完成（--no-start 未启动）。启动命令：docker compose up -d"
    exit 0
  fi
  log "启动 Docker Compose 服务（PostgreSQL 16 + Redis + 迁移 + API）..."
  docker compose up -d --build
  display_host="$HOST"; [ "$display_host" = "0.0.0.0" ] && display_host="127.0.0.1"
  healthy="no"
  for _ in $(seq 1 60); do
    if command -v curl >/dev/null 2>&1; then
      if curl -fsS "http://${display_host}:${PORT}/healthz" >/dev/null 2>&1; then healthy="yes"; break; fi
    else
      if python3 -c "import urllib.request,sys; urllib.request.urlopen('http://${display_host}:${PORT}/healthz', timeout=2)" >/dev/null 2>&1; then healthy="yes"; break; fi
    fi
    sleep 1
  done
  if [ "$healthy" != "yes" ]; then
    log "服务尚未通过健康检查，请查看：docker compose logs -f api"
    exit 1
  fi
  log "服务已启动；停止：docker compose down"
  print_summary
  exit 0
fi

write_local_env

if [ ! -x .venv/bin/python ]; then
  log "创建 Python 3.12 虚拟环境 .venv ..."
  if command -v uv >/dev/null 2>&1; then
    uv venv --python 3.12 .venv
    log "使用 uv 安装依赖 ..."
    uv pip install --python .venv/bin/python -r requirements.txt
  else
    py="${AIIS_PYTHON:-}"
    if [ -z "$py" ]; then
      if command -v python3.12 >/dev/null 2>&1; then
        py="$(command -v python3.12)"
      elif command -v python3 >/dev/null 2>&1 && python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)'; then
        py="$(command -v python3)"
      fi
    fi
    [ -n "$py" ] || die "未找到 Python 3.12+；请安装 Python 3.12 / uv，或使用：./install.sh --docker"
    "$py" -m venv .venv
    .venv/bin/python -m pip install --upgrade pip
    log "安装依赖（requirements.txt）..."
    .venv/bin/python -m pip install -r requirements.txt
  fi
else
  log "复用已有 .venv"
fi

log "校验迁移链并执行数据库迁移 ..."
.venv/bin/python scripts/migration_guard.py check
.venv/bin/alembic upgrade head

if [ "$START" = "no" ]; then
  log "安装完成（--no-start）。启动命令：.venv/bin/python -m app.cli serve --host $HOST --port $PORT"
  print_summary
  exit 0
fi

if [ "$FOREGROUND" = "yes" ]; then
  log "前台启动服务（Ctrl+C 停止）..."
  exec .venv/bin/python -m app.cli serve --host "$HOST" --port "$PORT"
fi

if [ -f data/server.pid ]; then
  old_pid="$(cat data/server.pid 2>/dev/null || true)"
  if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
    log "服务已在运行（PID ${old_pid}）；如需重启请先执行：kill \$(cat data/server.pid)"
    print_summary
    exit 0
  fi
  rm -f data/server.pid
fi
if [ -f data/server.log ] && [ "$(wc -c < data/server.log 2>/dev/null || echo 0)" -gt 10485760 ]; then
  mv data/server.log data/server.log.1
  log "已轮转 data/server.log -> data/server.log.1（超过 10MB）"
fi
log "后台启动服务，日志：data/server.log，PID：data/server.pid"
nohup .venv/bin/python -m app.cli serve --host "$HOST" --port "$PORT" >> data/server.log 2>&1 &
server_pid=$!
echo "$server_pid" > data/server.pid
healthy="no"
for _ in $(seq 1 30); do
  if command -v curl >/dev/null 2>&1; then
    if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then healthy="yes"; break; fi
  else
    if python3 -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:${PORT}/healthz', timeout=2)" >/dev/null 2>&1; then healthy="yes"; break; fi
  fi
  sleep 1
done
if [ "$healthy" != "yes" ]; then
  log "服务未通过健康检查，停止进程并输出最近日志："
  kill "$server_pid" 2>/dev/null || true
  rm -f data/server.pid
  tail -n 20 data/server.log >&2 || true
  exit 1
fi
print_summary
log "停止服务：kill \$(cat data/server.pid)"
