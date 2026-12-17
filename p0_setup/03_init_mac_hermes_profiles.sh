#!/usr/bin/env bash
set -euo pipefail

# P0: Mac (M5 Pro + oMLX) 3 个 Hermes Profile 幂等初始化与配置脚本 (v2)
# 使用前请确认：
#   export OMLX_BASE_URL="http://127.0.0.1:8888/v1"
#   export OMLX_API_KEY="你的oMLX_API_Key"
#   export MAC_TAILSCALE_IP="100.x.y.z"               # Tailscale IP（或局域网 IP）

: "${OMLX_BASE_URL:=http://127.0.0.1:8888/v1}"
: "${OMLX_API_KEY:?请先 export OMLX_API_KEY=你的oMLX_API_Key}"
: "${MAC_TAILSCALE_IP:?请先 export MAC_TAILSCALE_IP=你的Mac的Tailscale_IP}"

HERMES_PROFILES_DIR="${HOME}/.hermes/profiles"

PROFILES=(
  "researcher|Qwen4-35B-A3B-4bit|8651"
  "constructor|Qwen4-35B-A3B-4bit|8652"
  "quantdev|Qwen4-35B-A3B-4bit|8653"
)

update_config_yaml() {
  local cfg_file="$1"
  local model="$2"
  local base_url="$3"

  python3 - "$cfg_file" "$model" "$base_url" <<'PYEOF'
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
model, base_url = sys.argv[2], sys.argv[3]

lines = cfg_path.read_text(encoding="utf-8").splitlines() if cfg_path.exists() else []
out: list[str] = []
in_model = False
replaced_model = False

new_block = [
    "model:",
    f"  default: {model}",
    "  provider: openai-api",
    f"  base_url: {base_url}",
]

for line in lines:
    if line.startswith("model:"):
        out.extend(new_block)
        in_model = True
        replaced_model = True
        continue
    if in_model:
        if line.startswith((" ", "\t")) or line.strip() == "":
            continue
        in_model = False
    out.append(line)

if not replaced_model:
    out = new_block + out

cfg_path.write_text("\n".join(out) + "\n", encoding="utf-8")
PYEOF
}

for entry in "${PROFILES[@]}"; do
  IFS='|' read -r name model port <<< "${entry}"
  echo "=== 配置 Mac Profile: ${name} (${model} @ ${MAC_TAILSCALE_IP}:${port}) ==="

  if hermes profile list | grep -qw "${name}"; then
    echo "  [exists] profile ${name}"
  else
    hermes profile create "${name}"
  fi

  pdir="${HERMES_PROFILES_DIR}/${name}"
  mkdir -p "${pdir}"

  soul_file="${pdir}/SOUL.md"
  case "${name}" in
    researcher)
      cat > "${soul_file}" <<'EOF'
# 角色：量化研究员 (Alpha Researcher)
专注于 XAUUSD-ECN 与 NAS100 策略研究。
硬性约束：
1. 假设先行，再看数据；回测必须包含点差、滑点与隔夜利息（周三三倍）。
2. 严禁触碰 OOS 样本外数据；如实记录尝试变体次数用于多重检验校正。
EOF
      ;;
    constructor)
      cat > "${soul_file}" <<'EOF'
# 角色：组合构建与优化师 (Portfolio Constructor)
负责多信号正交化、双品种相关性与风险敞口控制。单策略最大回撤与流动性约束不可擅自放宽。
EOF
      ;;
    quantdev)
      cat > "${soul_file}" <<'EOF'
# 角色：量化开发工程师 (Quant Dev)
负责将研究原型工程化为生产级 Python / MQL5 代码。
硬性约束：保持研究与生产信号逐笔一致；严禁直接向主分支合并代码；所有异常与订单路径必须可审计。
EOF
      ;;
  esac
  echo "  [ok] 已写入 ${soul_file}"

  env_file="${pdir}/.env"
  existing_key=""
  if [[ -f "${env_file}" ]]; then
    existing_key="$(grep -E '^API_SERVER_KEY=' "${env_file}" | head -n1 | cut -d= -f2- || true)"
  fi
  api_key="${existing_key:-$(openssl rand -hex 24)}"

  cat > "${env_file}" <<EOF
OPENAI_API_KEY=${OMLX_API_KEY}
OPENAI_BASE_URL=${OMLX_BASE_URL}
API_SERVER_ENABLED=true
API_SERVER_HOST=${MAC_TAILSCALE_IP}
API_SERVER_PORT=${port}
API_SERVER_KEY=${api_key}
API_SERVER_MODEL_NAME=${name}
EOF
  chmod 600 "${env_file}"
  echo "  [ok] 已写入 ${env_file} (权限 600)"

  update_config_yaml "${pdir}/config.yaml" "${model}" "${OMLX_BASE_URL}"
  echo "  [ok] 已更新 ${pdir}/config.yaml"
done

echo "✅ Mac 3 个研究 Profile 配置完成。"
