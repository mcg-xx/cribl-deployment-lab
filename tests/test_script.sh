#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
bash -n "$ROOT/script.sh"
python3 -m unittest discover -s "$ROOT/tests" -p test_runtime.py
