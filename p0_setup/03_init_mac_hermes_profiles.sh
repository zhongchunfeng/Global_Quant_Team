#!/usr/bin/env bash
set -euo pipefail

# Mac 研究面 (M5 Pro) 3 个 Hermes Profile 幂等配置脚本 (v3 · 保护 Google OAuth + 动态标的池)
# 关键安全原则：
#   1. researcher / constructor 现网采用 Google OAuth + gemini-4-neon，本脚本严禁覆写破坏已有 OAuth provider/凭据；
#      仅非破坏性更新 SOUL.md 与 API Server 监听参数（如需全新登录请在交互终端运行 `hermes auth`）。
#   2. quantdev 涉及策略源码，默认保留本地 oMLX 配置（仅在设置 CONFIGURE_QUANTDEV_OMLX=1 时更新其 model 段）。
# 使用前请确认：
#   export MAC_TAILSCALE_IP="100.91.179.27"
#   可选：export CONFIGURE_QUANTDEV_OMLX=1 OMLX_BASE_URL="http://127.0.0.1:8888/v1" OMLX_API_KEY="..."

: "${MAC_TAILSCALE_IP:?请先 export MAC_TAILSCALE_IP=你的Mac的Tailscale_IP}"
: "${OMLX_BASE_URL:=http://127.0.0.1:8888/v1}"
: "${OMLX_API_KEY:=}"
: "${CONFIGURE_QUANTDEV_OMLX:=0}"

HERMES_PROFILES_DIR="${HOME}/.hermes/profiles"

# 格式: "profile|provider_mode|model_id|port"
PROFILES=(
  "researcher|google-oauth|gemini-4-neon|8651"
  "constructor|google-oauth|gemini-4-neon|8652"
  "quantdev|omlx-local|Qwen4-35B-A3B-4bit|8653"
)

upsert_env_kv() {
  local env_file="$1"
  local key="$2"
  local val="$3"
  python3 - "$env_file" "$key" "$val" <<'PYEOF'
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
key, val = sys.argv[2], sys.argv[3]
lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
out: list[str] = []
replaced = False
for line in lines:
    if line.startswith(f"{key}="):
        out.append(f"{key}={val}")
        replaced = True
    else:
        out.append(line)
if not replaced:
    out.append(f"{key}={val}")
env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
PYEOF
}

update_quantdev_omlx_yaml() {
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
  IFS='|' read -r name provider_mode model port <<< "${entry}"
  echo "=== 配置 Mac Profile: ${name} (${provider_mode} / ${model} @ ${MAC_TAILSCALE_IP}:${port}) ==="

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
围绕 `symbol_registry` 动态活跃研究池与全市场低摩擦候选池开展标的物选择与策略研究。
硬性约束：
1. 标的物筛选以确定性成本/粒度/掉期/相关性硬指标为先，严禁凭空推荐券商不可交易或高摩擦合约。
2. 假设先行，再看数据；回测必须包含点差、滑点与隔夜利息（周三三倍）。
3. 严禁触碰 OOS 样本外数据；如实记录尝试变体次数用于多重检验校正。
EOF
      ;;
    constructor)
      cat > "${soul_file}" <<'EOF'
# 角色：组合构建与优化师 (Portfolio Constructor)
负责围绕 `symbol_registry` 动态活跃池进行跨资产相关性控制、亚欧美时段互补与风险预算分配。
硬性约束：严控活跃池容量上限（<= 12 品种）与同源宏观共振，单策略最大回撤与流动性约束不可擅自放宽。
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
  echo "  [ok] 已更新 ${soul_file}"

  env_file="${pdir}/.env"
  existing_key=""
  if [[ -f "${env_file}" ]]; then
    existing_key="$(grep -E '^API_SERVER_KEY=' "${env_file}" | head -n1 | cut -d= -f2- || true)"
  fi
  api_key="${existing_key:-$(openssl rand -hex 24)}"

  # 非破坏性更新 API Server 参数，绝不清空既有 Google OAuth 或自定义环境变量
  upsert_env_kv "${env_file}" "API_SERVER_ENABLED" "true"
  upsert_env_kv "${env_file}" "API_SERVER_HOST" "${MAC_TAILSCALE_IP}"
  upsert_env_kv "${env_file}" "API_SERVER_PORT" "${port}"
  upsert_env_kv "${env_file}" "API_SERVER_KEY" "${api_key}"
  upsert_env_kv "${env_file}" "API_SERVER_MODEL_NAME" "${name}"

  if [[ "${provider_mode}" == "google-oauth" ]]; then
    echo "  [preserve] 保留 ${pdir}/config.yaml 现有 Google OAuth 配置（预期模型: ${model}），未覆写 provider/凭据"
  elif [[ "${name}" == "quantdev" && "${CONFIGURE_QUANTDEV_OMLX}" == "1" ]]; then
    if [[ -n "${OMLX_API_KEY}" ]]; then
      upsert_env_kv "${env_file}" "OPENAI_API_KEY" "${OMLX_API_KEY}"
      upsert_env_kv "${env_file}" "OPENAI_BASE_URL" "${OMLX_BASE_URL}"
    fi
    update_quantdev_omlx_yaml "${pdir}/config.yaml" "${model}" "${OMLX_BASE_URL}"
    echo "  [ok] 已更新 quantdev 本地 oMLX 配置 (${model})"
  else
    echo "  [skip] quantdev 未启用 CONFIGURE_QUANTDEV_OMLX=1，保留现有 config.yaml"
  fi

  chmod 600 "${env_file}"
  echo "  [ok] 已保护 ${env_file} (权限 600)"
done

echo "✅ Mac 3 个研究 Profile 配置完成（Google OAuth 凭据零破坏）。"
