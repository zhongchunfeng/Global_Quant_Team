#!/usr/bin/env bash
set -euo pipefail

# P3.5-Web 一键幂等部署脚本（在 Intel NUC 上运行）
# 自动探测 n8n_postgres 所在 Docker 网络、准备持久化目录、安全检查 .env 权限并构建启动容器

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [[ ! -f ".env" ]]; then
  echo "错误: 未找到 ${SCRIPT_DIR}/.env" >&2
  echo "请先执行: cp .env.example .env && chmod 600 .env && nano .env" >&2
  exit 1
fi

# 强制收紧 .env 权限防止同机越权读取
chmod 600 .env

if grep -q "REPLACE_WITH_" .env; then
  echo "错误: .env 中仍包含未替换的 REPLACE_WITH_ 占位符，请先填入真实强密码后再部署。" >&2
  exit 1
fi

# 自动探测 n8n_postgres 当前加入的第一个 Docker 网络
DETECTED_NET="$(docker inspect n8n_postgres --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{break}}{{end}}' 2>/dev/null || true)"
if [[ -z "$DETECTED_NET" ]]; then
  echo "错误: 未检测到运行中的 n8n_postgres 容器，请先确认 n8n 基础设施已启动。" >&2
  exit 1
fi

echo "[1/4] 探测到 n8n_postgres 所属 Docker 网络: ${DETECTED_NET}"
if grep -q '^N8N_DOCKER_NETWORK=' .env; then
  sed -i "s|^N8N_DOCKER_NETWORK=.*|N8N_DOCKER_NETWORK=${DETECTED_NET}|" .env
else
  echo "N8N_DOCKER_NETWORK=${DETECTED_NET}" >> .env
fi

# 创建持久化目录并确保 UID 1000 可写（兼容只读挂载的 p0/p1/p3 目录防启动报错）
set -a
# shellcheck disable=SC1091
source .env
set +a

echo "[2/4] 准备宿主机脚本目录与报告持久化目录..."
mkdir -p \
  "${HOST_P0_DIR:-$HOME/docker/p0_setup}" \
  "${HOST_P1_DIR:-$HOME/docker/p1_hk_bridge}" \
  "${HOST_P3_DIR:-$HOME/docker/p3_research_pipeline}" \
  "${HOST_P35_DIR:-$HOME/docker/p3_5_aaia_blackbox}/audit_reports" \
  "${HOST_P35_DIR:-$HOME/docker/p3_5_aaia_blackbox}/decision_dossiers" \
  "${HOST_P35_DIR:-$HOME/docker/p3_5_aaia_blackbox}/task_logs"

echo "[3/4] 构建并幂等启动 quant_ops_console 容器..."
docker compose up -d --build

echo "[4/4] 等待健康检查..."
for i in $(seq 1 15); do
  if curl -fsS "http://127.0.0.1:${CONSOLE_PORT:-8710}/healthz" >/dev/null 2>&1; then
    echo "✅ Quant Team 全栈指挥中心 V3 已就绪！"
    echo "   Tailscale 访问地址: http://${CONSOLE_BIND_IP:-100.75.93.73}:${CONSOLE_PORT:-8710}"
    echo "   本机回环地址:       http://127.0.0.1:${CONSOLE_PORT:-8710}"
    docker ps --filter "name=quant_ops_console" --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
    exit 0
  fi
  sleep 1
done

echo "错误: 容器启动超时，请检查日志: docker logs --tail 50 quant_ops_console" >&2
exit 1
