#!/usr/bin/env bash
set -euo pipefail

# 幂等安装 3 席 Mac Hermes 专属量化技能并校验 YAML frontmatter

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILLS_SRC_ROOT="${SCRIPT_DIR}/hermes_skills"
TARGET_ROOT="${HOME}/.hermes/profiles"

usage() {
  cat <<'EOF'
用法: install_mac_skills.sh [--target-root <DIR>]

选项:
  --target-root <DIR>   目标 Hermes profiles 根目录（默认 ~/.hermes/profiles）
  -h, --help            显示帮助
EOF
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --target-root)
        [[ $# -ge 2 ]] || { echo "错误: --target-root 缺少路径参数" >&2; exit 2; }
        TARGET_ROOT="$2"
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

validate_skill_frontmatter() {
  local skill_file="$1"
  local expected_name="$2"

  python3 - "$skill_file" "$expected_name" <<'PY'
import re
import sys
from pathlib import Path

skill_path = Path(sys.argv[1])
expected_name = sys.argv[2]
text = skill_path.read_text(encoding="utf-8")

match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", text, flags=re.S)
if not match:
    print(f"错误: {skill_path} 缺少合法 YAML frontmatter 边界 (---)", file=sys.stderr)
    sys.exit(1)

fm = match.group(1)
required_patterns = {
    "name": rf"^name:\s*{re.escape(expected_name)}\s*$",
    "description": r"^description:\s*.+$",
    "version": r"^version:\s*.+$",
    "author": r"^author:\s*.+$",
    "license": r"^license:\s*.+$",
    "platforms": r"^platforms:\s*\[.*macos.*\]\s*$",
    "metadata": r"^metadata:\s*$",
    "hermes": r"^\s{2}hermes:\s*$",
    "tags": r"^\s{4}tags:\s*\[.+\]\s*$",
    "category": r"^\s{4}category:\s*\S+\s*$",
}

missing = [k for k, pat in required_patterns.items() if not re.search(pat, fm, flags=re.M)]
if missing:
    print(f"错误: {skill_path} frontmatter 缺少必填字段或格式非法: {missing}", file=sys.stderr)
    sys.exit(1)
PY
}

install_one_skill() {
  local role="$1"
  local skill_name="$2"
  local src_file="${SKILLS_SRC_ROOT}/${role}/${skill_name}/SKILL.md"
  local dest_dir="${TARGET_ROOT}/${role}/skills/quant/${skill_name}"
  local dest_file="${dest_dir}/SKILL.md"

  if [[ ! -f "$src_file" ]]; then
    echo "[skills] 错误: 源技能文件不存在: ${src_file}" >&2
    exit 1
  fi

  mkdir -p "$dest_dir"
  if [[ -f "$dest_file" ]] && cmp -s "$src_file" "$dest_file"; then
    echo "[skills] 已是最新（幂等跳过）: ${dest_file}"
  else
    cp "$src_file" "$dest_file"
    echo "[skills] 已安装技能: ${dest_file}"
  fi

  validate_skill_frontmatter "$dest_file" "$skill_name"
  echo "[skills] frontmatter 校验通过: ${role}/${skill_name}"
}

main() {
  parse_args "$@"
  install_one_skill "researcher" "quant-alpha-hypothesis"
  install_one_skill "quantdev" "quant-strategy-codegen"
  install_one_skill "constructor" "quant-portfolio-review"
  echo "[skills] 3 席量化专属技能安装与校验全部完成 (target=${TARGET_ROOT})"
}

main "$@"
