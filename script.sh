#!/usr/bin/env bash
# The dashboard and CLI share one implementation for deployment identity and safety.
set -euo pipefail
SCRIPT_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec python3 "$SCRIPT_ROOT/ui/runtime.py" "$@"
