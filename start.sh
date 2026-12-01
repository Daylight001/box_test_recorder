#!/usr/bin/env bash
set -euo pipefail
python=${BOX_RECORDER_PYTHON:-python}
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec "$python" -B "$root/app.py" "$@"
