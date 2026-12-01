#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
bundle=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
command -v python3 >/dev/null || { echo '请先安装 Python 3，再运行本脚本。'; exit 1; }
exec python3 "$bundle/deploy/install-directory.py" --mode baota --bundle "$bundle" --directory "$bundle" "$@"
