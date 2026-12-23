#!/usr/bin/env bash
set -euo pipefail

# 幂等同步当前项目交付物至 Intel NUC (~/docker/)
# 默认仅同步脚本与服务目录，强制排除 .env、.DS_Store、缓存与运行产物

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NUC_HOST="${NUC_HOST:-spooner@100.75.93.73}"
NUC_BASE_DIR="${NUC_BASE_DIR:-~/docker}"
DRY_RUN="${DRY_RUN:-0}"

DIRS=(
  "p0_setup"
  "p1_hk_bridge"
  "p2_n8n_workflows"
  "p3_research_pipeline"
  "p3_5_aaia_blackbox"
  "p3_6_global_risk_layer"
  "p4_execution_engine"
)

RSYNC_OPTS=(
  -avz
  --exclude=".DS_Store"
  --include=".env.example"
  --exclude=".env"
  --exclude=".env.*"
  --exclude="__pycache__/"
  --exclude="*.pyc"
  --exclude="audit_reports/"
  --exclude="decision_dossiers/"
  --exclude="task_logs/"
  --exclude=".stitch/"
)

if [[ "${DRY_RUN}" == "1" ]]; then
  RSYNC_OPTS+=(--dry-run)
  echo "[INFO] DRY_RUN=1：仅演练，不执行实际传输"
fi

echo "[INFO] 源目录: ${REPO_ROOT}"
echo "[INFO] 目标节点: ${NUC_HOST}:${NUC_BASE_DIR}/"

for dir in "${DIRS[@]}"; do
  src="${REPO_ROOT}/${dir}/"
  if [[ ! -d "${src}" ]]; then
    echo "[WARN] 跳过不存在的目录: ${src}"
    continue
  fi
  echo "==> 同步 ${dir}/"
  rsync "${RSYNC_OPTS[@]}" "${src}" "${NUC_HOST}:${NUC_BASE_DIR}/${dir}/"
done

echo "[OK] 同步完成。"
