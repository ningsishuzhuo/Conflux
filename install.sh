#!/bin/sh
set -eu

dry_run=false
check_only=false
skip_orca=false
for arg in "$@"; do
  case "$arg" in
    --check) check_only=true ;;
    --dry-run) dry_run=true ;;
    --skip-orca-check) skip_orca=true ;;
    *) echo "未知选项: $arg" >&2; exit 2 ;;
  esac
done
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
python=
for candidate in python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    python=$candidate
    break
  fi
done
if [ -z "$python" ]; then
  echo '需要 Python 3.10 或更新版本。' >&2
  exit 1
fi
if ! $skip_orca && ! command -v orca >/dev/null 2>&1; then
  echo '未找到 Orca CLI，请安装并加入 PATH；临时测试可使用 --skip-orca-check。' >&2
  exit 1
fi
check_link() {
  dest=$1 target=$2
  if [ -L "$dest" ]; then
    "$python" -c 'import os, sys
dest, target = sys.argv[1:]
sys.exit(not (os.path.exists(dest) and os.path.realpath(dest) == os.path.realpath(target)))
' "$dest" "$target" || { printf "%s\n" "符号链接失效或指向其他位置: $dest" "移除冲突软链后重跑 ./install.sh。" >&2; exit 1; }
  elif [ -e "$dest" ]; then
    echo "目标已存在且不是符号链接: $dest" >&2; exit 1
  elif $check_only; then
    echo "缺少符号链接: $dest" >&2; exit 1
  fi
}
command_link="$HOME/.local/bin/conflux"
skill_link="$HOME/.agents/skills/conflux-dispatch"
autonomy_link="$HOME/.agents/skills/conflux-autonomy"
gemini_skill_link="$HOME/.gemini/skills/conflux-dispatch"
gemini_autonomy_link="$HOME/.gemini/skills/conflux-autonomy"
claude_skill_link="$HOME/.claude/skills/conflux-dispatch"
claude_autonomy_link="$HOME/.claude/skills/conflux-autonomy"
manage_links() {
  "$1" "$command_link" "$root/bin/conflux"
  "$1" "$skill_link" "$root/.agents/skills/dispatch"
  "$1" "$autonomy_link" "$root/.agents/skills/autonomy"
  "$1" "$gemini_skill_link" "$root/.agents/skills/dispatch"
  "$1" "$gemini_autonomy_link" "$root/.agents/skills/autonomy"
  "$1" "$HOME/.gemini/config/skills/conflux-dispatch" "$root/.agents/skills/dispatch"
  "$1" "$HOME/.gemini/config/skills/conflux-autonomy" "$root/.agents/skills/autonomy"
  "$1" "$claude_skill_link" "$root/.agents/skills/dispatch"
  "$1" "$claude_autonomy_link" "$root/.agents/skills/autonomy"
}
install_link() {
  [ -L "$1" ] || ln -s "$2" "$1"
}
manage_links check_link
if $check_only; then
  echo '安装检查通过。'
  exit 0
fi
if $dry_run; then
  echo '试运行：检查通过，不写入文件。'
else
  mkdir -p "$HOME/.config/conflux" "$HOME/.local/state/conflux" "$HOME/.local/bin" "$HOME/.agents/skills" "$HOME/.gemini/skills" "$HOME/.gemini/config/skills" "$HOME/.claude/skills"
  policy="$HOME/.config/conflux/policy.json"
  if [ ! -e "$policy" ] && [ ! -L "$policy" ]; then
    temporary=$(mktemp "$policy.XXXXXX")
    trap 'rm -f "$temporary"' EXIT
    sed 's/"example"/"default"/g' "$root/policy.json" > "$temporary"
    "$python" -I -c 'import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from conflux_policy import load_routes
source, target = map(Path, sys.argv[2:])
if not load_routes(source):
    raise ValueError("empty policy")
try:
    os.link(source, target)
except FileExistsError:
    pass' "$root" "$temporary" "$policy"
  fi
  # Link whole directories so existing installs pick up new references on upgrade.
  manage_links install_link
  echo '安装完成。'
fi
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo 'export PATH="$HOME/.local/bin:$PATH"' ;; esac
echo '验证命令: conflux usage'
