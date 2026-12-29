#!/usr/bin/env bash
set -euo pipefail

# Mac -> NUC SSH 本地端口转发隧道管理脚本（仅绑定 127.0.0.1）
# 映射:
#   127.0.0.1:3001 -> NUC 127.0.0.1:3001   (Gitea)
#   127.0.0.1:8702 -> NUC 172.17.0.1:8702  (Quant Backtest Service)

NUC_HOST="${NUC_HOST:-spooner@100.75.93.73}"
CONTROL_SOCK="${QUANT_NUC_TUNNEL_SOCK:-$HOME/.ssh/quant-nuc-tunnel.sock}"
LOCAL_GITEA_PORT="${QUANT_LOCAL_GITEA_PORT:-3001}"
LOCAL_BACKTEST_PORT="${QUANT_LOCAL_BACKTEST_PORT:-8702}"

usage() {
  cat <<'EOF'
用法: 00_nuc_tunnel.sh [start|stop|status]

环境变量（可选覆盖）:
  NUC_HOST                 默认 spooner@100.75.93.73
  QUANT_NUC_TUNNEL_SOCK    默认 ~/.ssh/quant-nuc-tunnel.sock
  QUANT_LOCAL_GITEA_PORT   默认 3001
  QUANT_LOCAL_BACKTEST_PORT 默认 8702
EOF
}

validate_port() {
  local name="$1"
  local value="$2"
  if [[ ! "$value" =~ ^[1-9][0-9]{0,4}$ ]] || (( value < 1 || value > 65535 )); then
    echo "[tunnel] 错误: ${name} 必须为 1~65535 之间的纯数字端口（当前值: '${value}'）" >&2
    exit 2
  fi
}

check_control_master() {
  ssh -S "$CONTROL_SOCK" -O check "$NUC_HOST" >/dev/null 2>&1
}

check_local_port() {
  local port="$1"
  if command -v nc >/dev/null 2>&1; then
    nc -z -w 2 127.0.0.1 "$port" >/dev/null 2>&1
    return $?
  fi
  curl -fsS --max-time 2 "http://127.0.0.1:${port}/" >/dev/null 2>&1
}

check_backtest_health() {
  curl -fsS --max-time 3 "http://127.0.0.1:${LOCAL_BACKTEST_PORT}/health" 2>/dev/null
}

cmd_status() {
  local ok=0
  local sock_state="DOWN"
  local gitea_state="DOWN"
  local bt_state="DOWN"
  local bt_health=""

  if check_control_master; then
    sock_state="UP"
  else
    ok=1
  fi

  if check_local_port "$LOCAL_GITEA_PORT"; then
    gitea_state="UP"
  else
    ok=1
  fi

  if bt_health="$(check_backtest_health)"; then
    bt_state="UP"
  else
    ok=1
  fi

  echo "[tunnel] host=${NUC_HOST} sock=${CONTROL_SOCK} master=${sock_state}"
  echo "[tunnel] gitea=127.0.0.1:${LOCAL_GITEA_PORT} (${gitea_state})"
  if [[ "$bt_state" == "UP" ]]; then
    echo "[tunnel] backtest=127.0.0.1:${LOCAL_BACKTEST_PORT} (${bt_state}) health=${bt_health}"
  else
    echo "[tunnel] backtest=127.0.0.1:${LOCAL_BACKTEST_PORT} (${bt_state})"
  fi

  return "$ok"
}

cmd_start() {
  local sock_dir
  sock_dir="$(dirname "$CONTROL_SOCK")"
  if [[ ! -d "$sock_dir" ]]; then
    mkdir -p "$sock_dir"
    chmod 700 "$sock_dir"
  fi

  if check_control_master; then
    echo "[tunnel] SSH 隧道已处于运行状态（幂等跳过）"
    cmd_status
    return $?
  fi

  if [[ -S "$CONTROL_SOCK" || -e "$CONTROL_SOCK" ]]; then
    rm -f "$CONTROL_SOCK"
  fi

  echo "[tunnel] 正在建立到 ${NUC_HOST} 的本地环回 SSH 隧道..."
  ssh \
    -M \
    -S "$CONTROL_SOCK" \
    -fnNT \
    -o ExitOnForwardFailure=yes \
    -o ServerAliveInterval=30 \
    -o ServerAliveCountMax=3 \
    -o BatchMode=yes \
    -L "127.0.0.1:${LOCAL_GITEA_PORT}:127.0.0.1:3001" \
    -L "127.0.0.1:${LOCAL_BACKTEST_PORT}:172.17.0.1:8702" \
    "$NUC_HOST"

  # 等待端口就绪（最多 3 秒）
  local attempt
  for attempt in 1 2 3 4 5 6; do
    if check_backtest_health >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done

  cmd_status
}

cmd_stop() {
  if check_control_master; then
    ssh -S "$CONTROL_SOCK" -O exit "$NUC_HOST" >/dev/null 2>&1 || true
    rm -f "$CONTROL_SOCK"
    echo "[tunnel] SSH 隧道已关闭"
    return 0
  fi

  if [[ -S "$CONTROL_SOCK" || -e "$CONTROL_SOCK" ]]; then
    rm -f "$CONTROL_SOCK"
    echo "[tunnel] 已清理残留控制套接字: ${CONTROL_SOCK}"
    return 0
  fi

  echo "[tunnel] SSH 隧道未运行（幂等跳过）"
  return 0
}

main() {
  local action="${1:-status}"
  case "$action" in
    -h|--help)
      usage
      return 0
      ;;
  esac

  validate_port "QUANT_LOCAL_GITEA_PORT" "$LOCAL_GITEA_PORT"
  validate_port "QUANT_LOCAL_BACKTEST_PORT" "$LOCAL_BACKTEST_PORT"

  case "$action" in
    start)
      cmd_start
      ;;
    stop)
      cmd_stop
      ;;
    status)
      cmd_status
      ;;
    *)
      echo "[tunnel] 错误: 未知子命令 '${action}'" >&2
      usage >&2
      exit 2
      ;;
  esac
}

main "$@"
