#!/usr/bin/env bash
set -euo pipefail

# P0: 幂等初始化 n8n_postgres 中的 quant_ops 数据库（自动读取容器内 POSTGRES_USER / POSTGRES_DB）
# 前置：export QUANT_DB_PASS='你的强密码'（不要加 sudo 运行）

: "${QUANT_DB_PASS:?请先执行 export QUANT_DB_PASS=你的强密码}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PG_CONTAINER="${PG_CONTAINER:-n8n_postgres}"

echo "[1/3] 检查容器 ${PG_CONTAINER} 状态..."
docker inspect -f '{{.State.Running}}' "${PG_CONTAINER}" | grep -q true

echo "[2/3] 读取容器内超级用户与默认库名..."
PG_SUPERUSER="${PG_SUPERUSER:-$(docker exec "${PG_CONTAINER}" printenv POSTGRES_USER)}"
PG_DEFAULT_DB="${PG_DEFAULT_DB:-$(docker exec "${PG_CONTAINER}" printenv POSTGRES_DB)}"

echo "[3/3] 执行幂等 DDL (user=${PG_SUPERUSER}, db=${PG_DEFAULT_DB})..."
docker exec -i "${PG_CONTAINER}" \
  psql -U "${PG_SUPERUSER}" -d "${PG_DEFAULT_DB}" -v ON_ERROR_STOP=1 -v app_pass="${QUANT_DB_PASS}" \
  < "${SCRIPT_DIR}/01_init_quant_ops_db.sql"

echo "✅ quant_ops 数据库初始化完成。"
