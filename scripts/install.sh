#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"
if [[ ! -x .venv/bin/python ]]; then python3 -m venv .venv; fi
if [[ -f requirements.lock ]]; then
  .venv/bin/python -m pip install -r requirements.lock
fi
.venv/bin/python -m pip install -e '.[test]'
echo 'Analog Copilot v1.0 installed. Start with scripts/start-service.sh and attach with analog-copilot harness attach.'
