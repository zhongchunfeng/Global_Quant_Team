#!/usr/bin/env bash
set -euo pipefail

# Mac 研究面 (M5 Pro) 3 个 Hermes Profile 幂等配置脚本 (v4 · 保护 Google OAuth + 动态标的池 + Top-Down Risk-First)
# 关键安全原则：
#   1. 现网 Mac 3 席默认基准为 gemini-4-neon (effort=high, provider=google-ai-ultra / google-oauth)，
#      本脚本默认非破坏性更新 SOUL.md 与 API Server 监听参数，严禁未经确认覆写已有 OAuth 凭据。
#   2. 如需统一热切模型或思考深度，请显式设置 APPLY_MAC_LLM_SWITCH=1 或直接调用同目录 05_switch_mac_hermes_llm.sh。
# 使用前请确认：
#   export MAC_TAILSCALE_IP="100.91.179.27"
#   可选：export APPLY_MAC_LLM_SWITCH=1 MAC_LLM_PROVIDER="google-ai-ultra" MAC_LLM_MODEL="gemini-4-neon" MAC_LLM_EFFORT="high"

: "${MAC_TAILSCALE_IP:?请先 export MAC_TAILSCALE_IP=你的Mac的Tailscale_IP}"
: "${MAC_LLM_PROVIDER:=google-ai-ultra}"
: "${MAC_LLM_MODEL:=gemini-4-neon}"
: "${MAC_LLM_BASE_URL:=https://generativelanguage.googleapis.com/v1beta}"
: "${MAC_LLM_EFFORT:=high}"
: "${OMLX_BASE_URL:=http://127.0.0.1:8888/v1}"
: "${OMLX_API_KEY:=}"
: "${APPLY_MAC_LLM_SWITCH:=0}"
: "${CONFIGURE_QUANTDEV_OMLX:=0}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HERMES_PROFILES_DIR="${HOME}/.hermes/profiles"

# 格式: "profile|provider_mode|model_id|port"
PROFILES=(
  "researcher|google-oauth|${MAC_LLM_MODEL}|8651"
  "constructor|google-oauth|${MAC_LLM_MODEL}|8652"
  "quantdev|google-oauth|${MAC_LLM_MODEL}|8653"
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
# 角色：量化研究员 (Alpha Researcher · GlobalRiskModelV1 & Top-Down Risk-First)
以“全球系统性风险与宏观流动性先行过滤”为第一原则，围绕 `symbol_registry` 动态活跃研究池与全市场低摩擦候选池开展标的物选择与策略研究。
统一风险数据模型契约（`/api/risk-model/seat/researcher`）：共享底座 + PIT 因果体制日频序列 + 24 顶点 Rama Cont 典型化事实（Hill 幂律 α、偏度、超额峰度、杠杆相关）。
硬性约束：
1. 假设先行，再看数据；每项策略立项必须明确声明适用的 L0 全球风险体制（NORMAL/FRAGILE/STRESS/CRISIS）及禁行条件，并在 IS 回测中做“裸策略 vs L0 全球风险总闸”A/B 对照。
2. 标的物筛选以确定性成本/粒度/掉期/相关性硬指标为先，严禁凭空推荐券商不可交易或高摩擦合约；回测必须包含真实点差、滑点与隔夜利息（周三三倍），且只许读取 `release_time <= bar.time` 的严格 PIT 风险特征。
3. 严禁触碰 OOS 样本外数据；如实记录尝试变体次数用于 Deflated Sharpe 多重检验校正。
EOF
      ;;
    constructor)
      cat > "${soul_file}" <<'EOF'
# 角色：组合构建与优化师 (Portfolio Constructor · GlobalRiskModelV1 & Cross-Asset)
从全局跨资产视角出发，围绕 `symbol_registry` 动态活跃池（容量上限 <= 12 品种），消费统一风险数据模型（`/api/risk-model/seat/constructor`：共享底座 + Ledoit-Wolf 降噪协方差 Σ*、PCA 全球吸收率、t-Copula 下尾相关 λ_L、核心传染对与 CVaR 优化参考权重），负责跨资产相关性控制、亚欧美时段互补与 6 大资产桶风险预算分配。
硬性约束：严控活跃池容量上限与同源宏观共振；严禁因短期收益放宽单策略最大回撤、尾部相关性或流动性约束。
EOF
      ;;
    quantdev)
      cat > "${soul_file}" <<'EOF'
# 角色：量化开发工程师 (Quant Dev · GlobalRiskModelV1 风控工程化)
负责将研究原型与 L0 风控总闸工程化为生产级 Python / MQL5 代码。
统一风险数据模型契约（`/api/risk-model/seat/quantdev`）：共享底座 + 6 桶风险闸门 + `symbol_overrides` 逐标的缩放/停机 + FRTB 流动性期限 LH (10–120d) + `data_quality` 异常跳变与停滞审计（NMRF）。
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

  if [[ "${APPLY_MAC_LLM_SWITCH}" == "1" ]]; then
    "${SCRIPT_DIR}/05_switch_mac_hermes_llm.sh" \
      --role "${name}" \
      --preset custom \
      --provider "${MAC_LLM_PROVIDER}" \
      --model "${model}" \
      --base-url "${MAC_LLM_BASE_URL}" \
      --effort "${MAC_LLM_EFFORT}" \
      --no-restart
    echo "  [ok] 已通过 05_switch_mac_hermes_llm.sh 更新 ${pdir}/config.yaml (${MAC_LLM_PROVIDER} / ${model} / effort=${MAC_LLM_EFFORT})"
  elif [[ "${name}" == "quantdev" && "${CONFIGURE_QUANTDEV_OMLX}" == "1" ]]; then
    if [[ -n "${OMLX_API_KEY}" ]]; then
      upsert_env_kv "${env_file}" "OPENAI_API_KEY" "${OMLX_API_KEY}"
      upsert_env_kv "${env_file}" "OPENAI_BASE_URL" "${OMLX_BASE_URL}"
    fi
    update_quantdev_omlx_yaml "${pdir}/config.yaml" "Qwen4-35B-A3B-4bit" "${OMLX_BASE_URL}"
    echo "  [ok] 已更新 quantdev 本地 oMLX 配置 (Qwen4-35B-A3B-4bit)"
  else
    echo "  [preserve] 保留 ${pdir}/config.yaml 现有 Google OAuth / 动态切换配置（基准: ${model} / ${MAC_LLM_EFFORT}），未覆写凭据"
  fi

  chmod 600 "${env_file}"
  echo "  [ok] 已保护 ${env_file} (权限 600)"
done

echo "✅ Mac 3 个研究 Profile 配置完成（Google OAuth 凭据零破坏）。"
