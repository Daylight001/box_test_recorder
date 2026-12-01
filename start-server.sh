#!/usr/bin/env bash
set -euo pipefail
umask 077
python=${BOX_RECORDER_PYTHON:-python}
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec "$python" -B "$root/server.py" "$@"
