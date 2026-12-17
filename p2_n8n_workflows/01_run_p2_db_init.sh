#!/usr/bin/env bash
set -euo pipefail

# P2 Task 1: 在 NUC 上幂等初始化 quant_ops 新增表（market_bars, blackout_events）
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SQL_FILE="${SCRIPT_DIR}/01_init_p2_tables.sql"

if [[ ! -f "$SQL_FILE" ]]; then
  echo "错误: 未找到 $SQL_FILE" >&2
  exit 1
fi

PG_USER="$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')"
if [[ -z "$PG_USER" ]]; then
  echo "错误: 无法从 n8n_postgres 容器读取 POSTGRES_USER" >&2
  exit 1
fi

echo "[1/2] 正在向 quant_ops 执行 P2 建表脚本 (超级用户: ${PG_USER})..."
docker exec -i n8n_postgres psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d postgres < "$SQL_FILE"

echo "[2/2] 验收表结构..."
docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -c "\dt"
echo "✅ Task 1 完成：market_bars 与 blackout_events 已就绪。"
