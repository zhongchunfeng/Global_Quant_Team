#!/usr/bin/env bash
set -euo pipefail

# P3 Task 1: 幂等初始化 P3 扩展表与预置 symbol_registry
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SQL_FILE="${SCRIPT_DIR}/01_init_p3_tables.sql"

if [[ ! -f "$SQL_FILE" ]]; then
  echo "错误: 未找到 ${SQL_FILE}" >&2
  exit 1
fi

PG_USER="$(docker exec n8n_postgres printenv POSTGRES_USER | tr -d '\r\n')"
if [[ -z "$PG_USER" ]]; then
  echo "错误: 无法读取 n8n_postgres 的 POSTGRES_USER" >&2
  exit 1
fi

echo "[1/2] 正在执行 P3 建表脚本 (超级用户: ${PG_USER})..."
docker exec -i n8n_postgres psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d postgres < "$SQL_FILE"

echo "[2/2] 验收品种注册中心与表清单..."
docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -c "SELECT symbol, asset_class, volume_min, volume_step, trade_stops_level, status, ingest_timeframes FROM symbol_registry ORDER BY symbol;"
docker exec -i n8n_postgres psql -U "$PG_USER" -d quant_ops -c "\dt"
echo "✅ P3 Task 1 数据库初始化完成。"
