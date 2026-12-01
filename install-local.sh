#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
bundle=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
[[ $EUID == 0 ]] || { echo '请使用 root 终端'; exit 1; }
if ! command -v python3 >/dev/null; then
    command -v apt-get >/dev/null || { echo '请先安装 Python 3'; exit 1; }
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y python3
fi
exec python3 "$bundle/deploy/install-directory.py" --mode generic --bundle "$bundle" --directory "$bundle" "$@"
