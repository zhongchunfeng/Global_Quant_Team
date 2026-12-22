#!/usr/bin/env bash
set -euo pipefail

# P3.6: Mac 3 席智能体（researcher / constructor / quantdev）LLM 动态幂等切换脚本
# 用法示例:
#   ./05_switch_mac_hermes_llm.sh --role all --preset gemini-neon-high
#   ./05_switch_mac_hermes_llm.sh --role researcher --preset omlx-qwen4
#   ./05_switch_mac_hermes_llm.sh --role quantdev --provider gemini --model gemini-4-neon --base-url https://generativelanguage.googleapis.com/v1beta --effort xhigh

if [[ "${EUID}" -eq 0 ]]; then
  echo "[ERROR] 禁止以 root 运行，请使用普通用户执行。" >&2
  exit 1
fi

ROLE="all"
PRESET="gemini-neon-high"
PROVIDER=""
MODEL=""
BASE_URL=""
EFFORT=""
RESTART="true"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --role) ROLE="$2"; shift 2 ;;
    --preset) PRESET="$2"; shift 2 ;;
    --provider) PROVIDER="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --base-url) BASE_URL="$2"; shift 2 ;;
    --effort) EFFORT="$2"; shift 2 ;;
    --no-restart) RESTART="false"; shift 1 ;;
    *) echo "[ERROR] 未知参数: $1" >&2; exit 2 ;;
  esac
done

case "${PRESET}" in
  gemini-neon-high)
    : "${PROVIDER:=google-ai-ultra}"
    : "${MODEL:=gemini-4-neon}"
    : "${BASE_URL:=https://generativelanguage.googleapis.com/v1beta}"
    : "${EFFORT:=high}"
    ;;
  gemini-neon-xhigh)
    : "${PROVIDER:=google-ai-ultra}"
    : "${MODEL:=gemini-4-neon}"
    : "${BASE_URL:=https://generativelanguage.googleapis.com/v1beta}"
    : "${EFFORT:=xhigh}"
    ;;
  gemini-carbon-high)
    : "${PROVIDER:=google-ai-ultra}"
    : "${MODEL:=gemini-4-carbon}"
    : "${BASE_URL:=https://generativelanguage.googleapis.com/v1beta}"
    : "${EFFORT:=high}"
    ;;
  gemini-hydrogen-high)
    : "${PROVIDER:=google-ai-ultra}"
    : "${MODEL:=gemini-4-hydrogen}"
    : "${BASE_URL:=https://generativelanguage.googleapis.com/v1beta}"
    : "${EFFORT:=high}"
    ;;
  omlx-qwen4)
    : "${PROVIDER:=openai-api}"
    : "${MODEL:=Qwen4-35B-A3B-4bit}"
    : "${BASE_URL:=http://127.0.0.1:8888/v1}"
    : "${EFFORT:=medium}"
    ;;
  custom)
    if [[ -z "${PROVIDER}" || -z "${MODEL}" || -z "${BASE_URL}" ]]; then
      echo "[ERROR] custom 模式必须提供 --provider / --model / --base-url" >&2
      exit 2
    fi
    : "${EFFORT:=high}"
    ;;
  *)
    echo "[ERROR] 不支持的 preset: ${PRESET}" >&2
    exit 2
    ;;
esac

case "${ROLE}" in
  all) TARGET_ROLES=("researcher" "constructor" "quantdev") ;;
  researcher|constructor|quantdev) TARGET_ROLES=("${ROLE}") ;;
  *) echo "[ERROR] --role 仅允许 all|researcher|constructor|quantdev" >&2; exit 2 ;;
esac

HERMES_PROFILES_DIR="${HOME}/.hermes/profiles"

update_yaml() {
  local cfg_file="$1"
  python3 - "$cfg_file" "$PROVIDER" "$MODEL" "$BASE_URL" "$EFFORT" <<'PYEOF'
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
provider, model, base_url, effort = sys.argv[2:6]
lines = cfg_path.read_text(encoding="utf-8").splitlines() if cfg_path.exists() else []

def upsert_block(src_lines: list[str], section: str, updates: dict[str, str]) -> list[str]:
    out: list[str] = []
    in_sec = False
    found_sec = False
    written_keys: set[str] = set()

    for line in src_lines:
        if line.startswith(f"{section}:"):
            found_sec = True
            in_sec = True
            out.append(line)
            continue
        if in_sec:
            if line and not line.startswith((" ", "\t")):
                for k, v in updates.items():
                    if k not in written_keys:
                        out.append(f"  {k}: {v}")
                in_sec = False
                out.append(line)
                continue
            stripped = line.strip()
            matched_k = None
            for k in updates:
                if stripped.startswith(f"{k}:"):
                    matched_k = k
                    break
            if matched_k is not None:
                out.append(f"  {matched_k}: {updates[matched_k]}")
                written_keys.add(matched_k)
            else:
                out.append(line)
            continue
        out.append(line)

    if in_sec:
        for k, v in updates.items():
            if k not in written_keys:
                out.append(f"  {k}: {v}")

    if not found_sec:
        if out and out[-1].strip() != "":
            out.append("")
        out.append(f"{section}:")
        for k, v in updates.items():
            out.append(f"  {k}: {v}")
    return out

lines = upsert_block(lines, "model", {
    "default": model,
    "provider": provider,
    "base_url": base_url,
})
lines = upsert_block(lines, "agent", {
    "reasoning_effort": effort,
})
cfg_path.parent.mkdir(parents=True, exist_ok=True)
cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PYEOF
}

for r in "${TARGET_ROLES[@]}"; do
  cfg="${HERMES_PROFILES_DIR}/${r}/config.yaml"
  update_yaml "${cfg}"
  echo "[OK] ${r} -> provider=${PROVIDER}, model=${MODEL}, effort=${EFFORT} (${cfg})"
  if [[ "${RESTART}" == "true" ]]; then
    if command -v hermes >/dev/null 2>&1; then
      hermes -p "${r}" gateway restart >/dev/null 2>&1 || true
    fi
  fi
done

echo "✅ Mac 席位 LLM 切换完成（目标: ${MODEL} / ${EFFORT} via ${PROVIDER}）。"
