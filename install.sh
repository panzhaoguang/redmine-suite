#!/usr/bin/env bash
# redmine-suite Linux/macOS 一键安装入口（转调跨平台 install.py）
# 用法: bash install.sh [--skills-dir <path>] [--uninstall] [--dry-run] [--yes] [--no-backup]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALLER="$HERE/install.py"

PY=""
for c in python3 python py; do
    if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
    echo "[redmine-suite] 错误: 未找到 Python（需 3.9+）" >&2
    exit 1
fi

PYARGS=()
if [ "$PY" = "py" ]; then PYARGS+=("-3"); fi

if ! "$PY" "${PYARGS[@]}" -c 'import sys; assert sys.version_info >= (3,9)' >/dev/null 2>&1; then
    echo "[redmine-suite] 错误: Python 版本过低（需 3.9+）" >&2
    exit 1
fi

exec "$PY" "${PYARGS[@]}" "$INSTALLER" --source-dir "$HERE" "$@"
