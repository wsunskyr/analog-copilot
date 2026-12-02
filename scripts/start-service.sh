#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"
export ANALOG_COPILOT_DATA="${ANALOG_COPILOT_DATA:-${EDASTACK_DATA:-$PROJECT_DIR/.runtime}}"
export EDASTACK_DATA="$ANALOG_COPILOT_DATA"
/usr/bin/mkdir -m 700 -p -- "$ANALOG_COPILOT_DATA"
if [[ "$(/usr/bin/stat -c '%u' -- "$ANALOG_COPILOT_DATA")" == "$(/usr/bin/id -u)" ]]; then
  /usr/bin/chmod 700 -- "$ANALOG_COPILOT_DATA"
fi
export ANALOG_COPILOT_LOCAL_DEFAULTS=1
export EDASTACK_LOCAL_DEFAULTS=1
export EDASTACK_VIRTUOSO_MODE="${EDASTACK_VIRTUOSO_MODE:-headless}"
export EDASTACK_VIRTUOSO_LIFECYCLE="${EDASTACK_VIRTUOSO_LIFECYCLE:-managed}"

PYTHON_BIN="${ANALOG_COPILOT_PYTHON:-$PROJECT_DIR/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3)"
fi

# Optionally append an external Virtuoso bridge source directory configured via
# ANALOG_COPILOT_BRIDGE_SRC / EDASTACK_BRIDGE_SRC or untracked config.local.json.
BRIDGE_SRC="${ANALOG_COPILOT_BRIDGE_SRC:-${EDASTACK_BRIDGE_SRC:-}}"
if [[ -z "$BRIDGE_SRC" && -f "$PROJECT_DIR/config.local.json" ]]; then
  BRIDGE_SRC="$("$PYTHON_BIN" -c 'import json, pathlib, sys
try:
    p = json.loads(pathlib.Path(sys.argv[1]).read_text()).get("bridge_src")
    cand = pathlib.Path(p).expanduser() if p else None
    print(cand if cand and cand.is_dir() else "")
except Exception:
    print("")' "$PROJECT_DIR/config.local.json" 2>/dev/null || true)"
fi
export PYTHONPATH="${PROJECT_DIR}${BRIDGE_SRC:+:$BRIDGE_SRC}${PYTHONPATH:+:$PYTHONPATH}"
exec "$PYTHON_BIN" -m edastack.cli serve
