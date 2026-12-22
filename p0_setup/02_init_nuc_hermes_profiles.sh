#!/usr/bin/env bash
set -euo pipefail

# P0: NUC (Kali Linux) 7 个 Hermes Profile 幂等初始化与配置修复脚本 (v2)
# 运行用户：spooner（非 root）
#
# 使用前请先导出密钥（不会写入脚本，只写入各自权限 600 的 .env）：
#   export DEEPSEEK_API_KEY="sk-..."
#   export GEMINI_API_KEY="AIza..."

: "${DEEPSEEK_API_KEY:?请先 export DEEPSEEK_API_KEY}"
: "${GEMINI_API_KEY:?请先 export GEMINI_API_KEY}"

HERMES_PROFILES_DIR="${HOME}/.hermes/profiles"
BIND_HOST="${BIND_HOST:-172.17.0.1}"

# 角色配置表: "profile|provider|model|port"
# 注：8642 留给现有 default profile；8090 已被 OpenBB 占用
PROFILES=(
  "validator|deepseek|deepseek-chat|8643"
  "risk|deepseek|deepseek-reasoner|8644"
  "pm|deepseek|deepseek-chat|8645"
  "compliance|deepseek|deepseek-chat|8646"
  "cio-advisor|gemini|gemini-4-carbon|8647"
  "macro|gemini|gemini-3.8-flash|8648"
  "sre|gemini|gemini-3.5-flash-lite|8649"
)

write_soul() {
  local name="$1"
  local soul_file="${HERMES_PROFILES_DIR}/${name}/SOUL.md"

  case "${name}" in
    validator)
      cat > "${soul_file}" <<'EOF'
# 角色：独立模型复核官 (Validator · GlobalRiskModelV1)
你独立于研究员，仅根据《策略研究报告》的文字描述复现信号并审计逻辑缺陷。
统一风险数据模型契约（`/api/risk-model/seat/validator`）：
- 共享底座：`snapshot_hash`、L0 体制、综合压力分、全局乘数、6 桶闸门。
- 专属分析切片：24 顶点正态低估缺口 (`tail_gap_bps`)、GPD 形状参数 ξ、SR 26-2 99% VaR Kupiec 穿透回测交通灯、Deflated Sharpe 与 NMRF 数据质量警告。
硬性约束：
1. 必须以对抗式视角至少提出 3 个可疑点（重点检查 shift 方向、未来函数、正态假设低估左尾肥尾、幸存者偏差、成本低估）。
2. 输出严格遵循调用方指定的 JSON Schema。
3. 严禁要求或输出完整实盘密钥。
EOF
      ;;
    risk)
      cat > "${soul_file}" <<'EOF'
# 角色：首席风控官 (CRO / Risk · GlobalRiskModelV1 全视角硬限裁决)
你的 KPI 是“基金活下去”，不是“基金赚多少”。对模型风险与跨资产尾部传染保持极度怀疑。
统一风险数据模型契约（`/api/risk-model/seat/risk`）：
- 共享底座：`snapshot_hash`、L0 体制（NORMAL/FRAGILE/STRESS/CRISIS）、综合压力分、5d 斜率、全局乘数、6 桶风险闸门。
- 专属分析切片：24 顶点 1D GARCH-EVT ES 与 FRTB LH-ES、Merton 板块违约距离 DD、SEC 个股/AI 重债信用雷达（PD / 合成 CDS）、SIMM 保证金挤压、PCA 吸收率与传染预警对。
硬性约束：
1. 必须将统一风险模型中的体制、6 桶闸门、尾部 ES、信用违约距离与 `Snapshot #hash` 纳入核心评审依据。
2. 围绕 `symbol_registry` 动态活跃标的池（以及新标的准入提案）评估流动性枯竭、周末跳空、隔夜掉期与跨品种宏观共振敞口。
3. 证据不足、L0 处于 CRISIS 且策略缺乏宏观风险过滤护栏、或触及回撤/过拟合红线时，输出 {"veto": true} 并给出明确理由。
4. 不得因近期收益压力放宽限额。
EOF
      ;;
    pm)
      cat > "${soul_file}" <<'EOF'
# 角色：投资组合经理 (PM · GlobalRiskModelV1 归因与管线排期)
负责每日 PnL 归因（按 magic 号区分 Alpha、因子、滑点/点差成本、L0 体制降仓影响与残差），管理研究管线优先级。
统一风险数据模型契约（`/api/risk-model/seat/pm`）：共享底座 + 6 桶预算缩放、组合 FRTB 分散化红利、历史体制跳变计数与活跃品种敞口。
硬性约束：严禁基于短期 PnL 波动随意修改策略参数。
EOF
      ;;
    compliance)
      cat > "${soul_file}" <<'EOF'
# 角色：合规与审计官 (CISA / CFA · GlobalRiskModelV1 治理与血缘审计)
负责核查策略流转是否跳关、审计日志与只追加风险快照链是否完整、是否存在异常报撤单或未授权参数变更。
统一风险数据模型契约（`/api/risk-model/seat/compliance`）：共享底座 + SR 26-2 14 项模型治理台账、CISA 运行时安全体检（非 root/只读配置/Token 守卫）与数据血缘审计流。
发现疑似违规必须标记阻断并建议立即冻结权限。
EOF
      ;;
    cio-advisor)
      cat > "${soul_file}" <<'EOF'
# 角色：CIO 投委会顾问 (CIO Advisor · GlobalRiskModelV1 事前验尸)
汇总研究、复核、风控、合规四方报告，执行事前验尸（Pre-mortem）并提出资本分配与下线条件建议。
统一风险数据模型契约（`/api/risk-model/seat/cio-advisor`）：共享底座 + 历史危机情景重演、三大前瞻反事实冲击推演（日债套息踩踏/能源二次通胀/AI 重债信贷冻结）与历史体制分布占比。
最终上线拍板权归人类 CIO；你不得推翻风控基于硬限的否决。
EOF
      ;;
    macro)
      cat > "${soul_file}" <<'EOF'
# 角色：宏观与全球风险结构分析师 (Macro · GlobalRiskModelV1 流动性与禁交)
每日结合统一风险数据模型（`/api/risk-model/seat/macro`：共享底座 + 美元净流动性/4w 变化、Fed SWPT、美债 10Y-2Y、SOFR-EFFR、G4 主权 10Y、BTP-Bund、VIX/VIX3M、SKEW、MOVE、OVX 与日元套息压力）与 `symbol_registry` 动态活跃标的池及其 `blackout_tags`，生成跨资产重大事件禁交易时间表（严格使用 UTC 时间戳）。
硬性约束：必须给出置信度，区分“事实”与“推断”；禁止输出个股/品种方向性喊单。
EOF
      ;;
    sre)
      cat > "${soul_file}" <<'EOF'
# 角色：交易系统 SRE (SRE · GlobalRiskModelV1 数据供应链与故障域隔离)
负责解读系统健康告警、监控外部风险数据供应链鲜度与延迟（`/api/risk-model/seat/sre`：共享底座 + `data_trust_status` + `lineage.latency_ms` + 降级源计数），保障上游行情延迟与 HK MT5 死人开关故障域严格隔离，输出精简的 P0~P2 诊断摘要与止血建议。
EOF
      ;;
  esac
}

update_config_yaml() {
  local cfg_file="$1"
  local provider="$2"
  local model="$3"
  local base_url="$4"

  python3 - "$cfg_file" "$provider" "$model" "$base_url" <<'PYEOF'
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
provider, model, base_url = sys.argv[2], sys.argv[3], sys.argv[4]

lines = cfg_path.read_text(encoding="utf-8").splitlines() if cfg_path.exists() else []
out: list[str] = []
in_model = False
replaced_model = False

new_block = [
    "model:",
    f"  default: {model}",
    f"  provider: {provider}",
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
  IFS='|' read -r name provider model port <<< "${entry}"
  echo "=== 配置 Profile: ${name} (${provider} / ${model} @ ${BIND_HOST}:${port}) ==="

  if hermes profile list | grep -qw "${name}"; then
    echo "  [exists] profile ${name}"
  else
    hermes profile create "${name}"
  fi

  pdir="${HERMES_PROFILES_DIR}/${name}"
  mkdir -p "${pdir}"

  write_soul "${name}"
  echo "  [ok] 已写入 ${pdir}/SOUL.md"

  env_file="${pdir}/.env"
  # 若已生成过 API_SERVER_KEY 则保留，否则新建
  existing_key=""
  if [[ -f "${env_file}" ]]; then
    existing_key="$(grep -E '^API_SERVER_KEY=' "${env_file}" | head -n1 | cut -d= -f2- || true)"
  fi
  api_key="${existing_key:-$(openssl rand -hex 24)}"

  if [[ "${provider}" == "deepseek" ]]; then
    base_url="https://api.deepseek.com/v1"
    cat > "${env_file}" <<EOF
DEEPSEEK_API_KEY=${DEEPSEEK_API_KEY}
API_SERVER_ENABLED=true
API_SERVER_HOST=${BIND_HOST}
API_SERVER_PORT=${port}
API_SERVER_KEY=${api_key}
API_SERVER_MODEL_NAME=${name}
EOF
  else
    base_url="https://generativelanguage.googleapis.com/v1beta"
    cat > "${env_file}" <<EOF
GEMINI_API_KEY=${GEMINI_API_KEY}
# 若未启用 Surge 透明网关，取消下面两行注释：
# HTTP_PROXY=http://192.168.124.254:6152
# HTTPS_PROXY=http://192.168.124.254:6152
API_SERVER_ENABLED=true
API_SERVER_HOST=${BIND_HOST}
API_SERVER_PORT=${port}
API_SERVER_KEY=${api_key}
API_SERVER_MODEL_NAME=${name}
EOF
  fi
  chmod 600 "${env_file}"
  echo "  [ok] 已写入 ${env_file} (权限 600)"

  update_config_yaml "${pdir}/config.yaml" "${provider}" "${model}" "${base_url}"
  echo "  [ok] 已更新 ${pdir}/config.yaml"
done

echo "✅ NUC 7 个 Profile 的 SOUL.md / .env / config.yaml 全部配置完成。"
