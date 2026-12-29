#!/usr/bin/env bash
set -euo pipefail

# Mac 研发工作区幂等初始化脚本
# 职责:
# 1. 创建 ~/.config/quant-team (0700) 与 mac_research.env.example (0600)，绝不覆盖已有 mac_research.env
# 2. 检查 NUC SSH 隧道连通性（支持 --skip-clone 离线演练）
# 3. 幂等 clone/fetch ~/quant_workspace/quant-strategies 并配置本地 git 身份与 osxkeychain（绝不写明文 Token 到 .git/config）
# 4. 可选 --sync-sdk-pr 将最新 SDK 与策略模板同步至 feat/sync-sdk-templates 分支并提 PR（绝不触碰 main）

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
TUNNEL_SCRIPT="${SCRIPT_DIR}/00_nuc_tunnel.sh"

CONFIG_DIR="${QUANT_CONFIG_DIR:-$HOME/.config/quant-team}"
WORKSPACE_DIR="${QUANT_WORKSPACE_DIR:-$HOME/quant_workspace/quant-strategies}"
GITEA_URL="${GITEA_URL:-http://127.0.0.1:3001}"
GITEA_REPO="${GITEA_REPO:-quant_cio/quant-strategies}"
SKIP_CLONE=0
SYNC_SDK_PR=0

usage() {
  cat <<'EOF'
用法: 01_init_mac_workspace.sh [选项]

选项:
  --skip-clone             离线演练模式，跳过隧道阻塞与 git clone/fetch
  --sync-sdk-pr            同步最新 strategy_sdk.py 与策略模板至 feat/sync-sdk-templates 分支并提 PR
  --workspace-dir <PATH>   覆盖本地策略仓库目录（默认 ~/quant_workspace/quant-strategies）
  --config-dir <PATH>      覆盖本地配置目录（默认 ~/.config/quant-team）
  -h, --help               显示帮助
EOF
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --skip-clone)
        SKIP_CLONE=1
        shift
        ;;
      --sync-sdk-pr)
        SYNC_SDK_PR=1
        shift
        ;;
      --workspace-dir)
        [[ $# -ge 2 ]] || { echo "错误: --workspace-dir 缺少参数" >&2; exit 2; }
        WORKSPACE_DIR="$2"
        shift 2
        ;;
      --config-dir)
        [[ $# -ge 2 ]] || { echo "错误: --config-dir 缺少参数" >&2; exit 2; }
        CONFIG_DIR="$2"
        shift 2
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        echo "错误: 未知选项 '$1'" >&2
        usage >&2
        exit 2
        ;;
    esac
  done
}

init_config_dir() {
  mkdir -p "$CONFIG_DIR"
  chmod 700 "$CONFIG_DIR"

  local example_file="${CONFIG_DIR}/mac_research.env.example"
  local active_file="${CONFIG_DIR}/mac_research.env"

  cat >"$example_file" <<'EOF'
# Mac 端研发闭环环境配置模板（请复制为 mac_research.env 并确保权限为 0600）
# 严禁将真实 Token 写入 Git 仓库或 .git/config
BACKTEST_AUTH_TOKEN=CHANGE_ME_BACKTEST_AUTH_TOKEN
GITEA_QUANTDEV_TOKEN=CHANGE_ME_GITEA_QUANTDEV_TOKEN
GITEA_URL=http://127.0.0.1:3001
GITEA_REPO=quant_cio/quant-strategies
BACKTEST_URL=http://127.0.0.1:8702
EOF
  chmod 600 "$example_file"
  echo "[init] 已写入环境模板: ${example_file} (0600)"

  if [[ ! -f "$active_file" ]]; then
    echo "[init] 提示: 尚未检测到 ${active_file}，请手动复制模板并填入真实凭据："
    echo "       cp \"${example_file}\" \"${active_file}\" && chmod 600 \"${active_file}\""
  else
    local perm
    perm="$(stat -f '%Lp' "$active_file" 2>/dev/null || stat -c '%a' "$active_file" 2>/dev/null || echo '')"
    if [[ -n "$perm" && "$perm" != "600" && "$perm" != "400" ]]; then
      echo "[init] 警告: ${active_file} 当前权限为 ${perm}，请立即收敛权限：" >&2
      echo "       chmod 600 \"${active_file}\"" >&2
    else
      echo "[init] 保留既有凭据文件: ${active_file}（绝不覆盖）"
    fi
  fi
}

check_tunnel() {
  if [[ "$SKIP_CLONE" -eq 1 ]]; then
    echo "[init] 已指定 --skip-clone，跳过 NUC 隧道强校验"
    return 0
  fi

  if [[ ! -x "$TUNNEL_SCRIPT" ]]; then
    echo "[init] 错误: 找不到可执行隧道脚本 ${TUNNEL_SCRIPT}" >&2
    exit 1
  fi

  if ! "$TUNNEL_SCRIPT" status; then
    echo "[init] 错误: NUC 本地 SSH 隧道未连通。请先运行：" >&2
    echo "       \"${TUNNEL_SCRIPT}\" start" >&2
    echo "       （若仅离线演练配置模板，可加 --skip-clone）" >&2
    exit 1
  fi
}

init_workspace_repo() {
  if [[ "$SKIP_CLONE" -eq 1 ]]; then
    echo "[init] 已指定 --skip-clone，跳过仓库 clone/fetch"
    return 0
  fi

  local clean_url="${GITEA_URL%/}/${GITEA_REPO}.git"
  mkdir -p "$(dirname "$WORKSPACE_DIR")"

  if [[ -d "${WORKSPACE_DIR}/.git" ]]; then
    echo "[init] 仓库已存在，执行 git fetch origin: ${WORKSPACE_DIR}"
    git -C "$WORKSPACE_DIR" fetch origin
  else
    if [[ -e "$WORKSPACE_DIR" && -n "$(ls -A "$WORKSPACE_DIR" 2>/dev/null || true)" ]]; then
      echo "[init] 错误: 目标目录非空且不是 Git 仓库: ${WORKSPACE_DIR}" >&2
      exit 1
    fi
    echo "[init] 正在克隆 ${clean_url} -> ${WORKSPACE_DIR}"
    git clone "$clean_url" "$WORKSPACE_DIR"
  fi

  # 强制安全校验：remote URL 不允许包含明文凭据
  local remote_url
  remote_url="$(git -C "$WORKSPACE_DIR" remote get-url origin 2>/dev/null || true)"
  if [[ "$remote_url" == *"@"* && "$remote_url" == http* ]]; then
    echo "[init] 错误: origin URL 包含凭据片段，请改为无凭据 URL 后重试" >&2
    exit 1
  fi

  git -C "$WORKSPACE_DIR" config user.name "quantdev"
  git -C "$WORKSPACE_DIR" config user.email "quantdev@quant.local"
  git -C "$WORKSPACE_DIR" config credential.helper osxkeychain
  echo "[init] 已配置仓库本地 Git 身份 (quantdev) 与 osxkeychain（零明文 Token 落盘）"
}

load_gitea_token_if_available() {
  if [[ -n "${GITEA_QUANTDEV_TOKEN:-}" && "${GITEA_QUANTDEV_TOKEN}" != CHANGE_ME* ]]; then
    printf '%s' "${GITEA_QUANTDEV_TOKEN}"
    return 0
  fi
  local active_file="${CONFIG_DIR}/mac_research.env"
  if [[ -f "$active_file" ]]; then
    local perm
    perm="$(stat -f '%Lp' "$active_file" 2>/dev/null || stat -c '%a' "$active_file" 2>/dev/null || echo '')"
    if [[ "$perm" != "600" && "$perm" != "400" ]]; then
      echo "[init] 错误: ${active_file} 权限必须为 600 或 400（当前为 '${perm:-unknown}'），拒绝读取敏感凭据。请执行: chmod 600 \"${active_file}\"" >&2
      exit 1
    fi
    local val
    val="$(grep -E '^(export[[:space:]]+)?GITEA_QUANTDEV_TOKEN=' "$active_file" | tail -n 1 | sed -E "s/^(export[[:space:]]+)?GITEA_QUANTDEV_TOKEN=//; s/^['\"]//; s/['\"]$//" || true)"
    if [[ -n "$val" && "$val" != CHANGE_ME* ]]; then
      printf '%s' "$val"
      return 0
    fi
  fi
  return 0
}

create_gitea_pr_via_api() {
  local branch="$1"
  local token="$2"
  local pr_title="chore(sdk): sync strategy_sdk and strategy templates"
  local pr_body="Automated sync from Global_Quant_Team mac_dev_kit. Review and merge by quant_cio only."

  local http_code
  http_code="$(
    GITEA_QUANTDEV_TOKEN="$token" \
    GITEA_URL="$GITEA_URL" \
    GITEA_REPO="$GITEA_REPO" \
    PR_HEAD="$branch" \
    PR_BASE="main" \
    PR_TITLE="$pr_title" \
    PR_BODY="$pr_body" \
    python3 - <<'PY'
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

token = os.environ.get("GITEA_QUANTDEV_TOKEN", "").strip()
gitea_url = os.environ.get("GITEA_URL", "").strip().rstrip("/")
gitea_repo = os.environ.get("GITEA_REPO", "").strip().strip("/")
parsed = urllib.parse.urlparse(gitea_url)
if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
    print("000")
    sys.exit(0)

url = f"{gitea_url}/api/v1/repos/{gitea_repo}/pulls"
payload = {
    "title": os.environ.get("PR_TITLE", ""),
    "head": os.environ.get("PR_HEAD", ""),
    "base": os.environ.get("PR_BASE", "main"),
    "body": os.environ.get("PR_BODY", ""),
}
data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
req = urllib.request.Request(
    url,
    data=data,
    method="POST",
    headers={
        "Authorization": f"token {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    },
)
try:
    with urllib.request.urlopen(req, timeout=20) as resp:
        print(resp.status)
except urllib.error.HTTPError as exc:
    print(exc.code)
except Exception:
    print("000")
PY
  )"

  if [[ "$http_code" == "201" ]]; then
    echo "[sync-sdk] 已自动创建 Gitea PR (${branch} -> main)，请由 quant_cio 审核合并"
  elif [[ "$http_code" == "409" ]]; then
    echo "[sync-sdk] 同名 PR 已存在（HTTP 409，幂等跳过）"
  else
    echo "[sync-sdk] 自动建 PR 返回 HTTP ${http_code}，请前往 ${GITEA_URL%/}/${GITEA_REPO}/pulls 手动确认 PR"
  fi
}

sync_sdk_templates_pr() {
  if [[ "$SYNC_SDK_PR" -ne 1 ]]; then
    return 0
  fi

  if [[ ! -d "${WORKSPACE_DIR}/.git" ]]; then
    echo "[sync-sdk] 错误: 本地仓库尚未初始化，无法执行 --sync-sdk-pr: ${WORKSPACE_DIR}" >&2
    exit 1
  fi

  local src_sdk="${REPO_ROOT}/p3_research_pipeline/backtest_engine/strategy_sdk.py"
  local src_tpl="${REPO_ROOT}/p3_research_pipeline/mac_dev_kit/template_strategy.py"
  local src_macro="${REPO_ROOT}/p3_research_pipeline/mac_dev_kit/template_macro_filtered_strategy.py"
  local f
  for f in "$src_sdk" "$src_tpl" "$src_macro"; do
    [[ -f "$f" ]] || { echo "[sync-sdk] 错误: 源文件缺失: ${f}" >&2; exit 1; }
  done

  local branch="feat/sync-sdk-templates"
  local base_ref="main"
  if git -C "$WORKSPACE_DIR" show-ref --verify --quiet "refs/remotes/origin/main"; then
    base_ref="origin/main"
  fi

  # 严禁触碰 main：始终切至 feat/sync-sdk-templates 分支
  if git -C "$WORKSPACE_DIR" show-ref --verify --quiet "refs/heads/${branch}"; then
    git -C "$WORKSPACE_DIR" checkout "$branch"
  else
    git -C "$WORKSPACE_DIR" checkout -b "$branch" "$base_ref"
  fi

  mkdir -p "${WORKSPACE_DIR}/sdk" "${WORKSPACE_DIR}/strategies/_template"
  cp "$src_sdk" "${WORKSPACE_DIR}/sdk/strategy_sdk.py"
  cp "$src_tpl" "${WORKSPACE_DIR}/strategies/_template/strategy.py"
  cp "$src_macro" "${WORKSPACE_DIR}/strategies/_template/macro_filtered_strategy.py"

  if [[ -z "$(git -C "$WORKSPACE_DIR" status --porcelain -- sdk/strategy_sdk.py strategies/_template/strategy.py strategies/_template/macro_filtered_strategy.py)" ]]; then
    echo "[sync-sdk] SDK 与模板均已是最新，无 diff（幂等跳过 commit/push）"
    return 0
  fi

  git -C "$WORKSPACE_DIR" add sdk/strategy_sdk.py strategies/_template/strategy.py strategies/_template/macro_filtered_strategy.py
  git -C "$WORKSPACE_DIR" commit -m "chore(sdk): sync latest strategy_sdk and strategy templates"

  if [[ "$SKIP_CLONE" -eq 1 ]]; then
    echo "[sync-sdk] 离线模式已完成本地分支 ${branch} commit，跳过远程 push/PR"
    return 0
  fi

  git -C "$WORKSPACE_DIR" push -u origin "$branch"
  local token
  token="$(load_gitea_token_if_available)"
  if [[ -n "$token" ]]; then
    create_gitea_pr_via_api "$branch" "$token"
  else
    echo "[sync-sdk] 已推送分支 ${branch}，请配置 GITEA_QUANTDEV_TOKEN 或前往 ${GITEA_URL%/}/${GITEA_REPO}/pulls 提 PR（绝不直接合并 main）"
  fi
}

main() {
  parse_args "$@"
  init_config_dir
  check_tunnel
  init_workspace_repo
  sync_sdk_templates_pr
  echo "[init] Mac 研发工作区初始化检查完成"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
