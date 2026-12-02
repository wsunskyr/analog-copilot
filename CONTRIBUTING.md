# Contributing

Contributions are reviewed as small, reproducible changes.  Keep generated
state, credentials, simulator output, and private process files out of commits.

## Local checks

From the repository root, install the project in a local virtual environment,
then run the same checks used by the open CI workflow.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
python scripts/ci_open_smoke.py --json
analog-copilot parity-check --check
analog-copilot compliance-check --check
python -m pytest -q
```

All CI checks are offline and require zero commercial EDA tools, licenses, or
bundled PDK profiles.

## Source and process-data boundary

- Commit source code, PDK-neutral Schema v2 topology skeletons, clean-room
  skills/rules, and synthetic fixtures only.
- Do not commit concrete foundry or site PDK declarations, process archives,
  model decks, layout databases, encrypted files, simulator licenses,
  credential material, personal home paths, or files received under a
  non-public agreement.
- Keep site-specific PDK profiles and settings in `~/.analog-copilot/pdk/`,
  `.analog-copilot/`, or untracked `config.local.json`.
- Run `analog-copilot compliance-check --check` before opening a pull request.
  Resolve every finding instead of suppressing the audit.

## Pull requests

Describe the behavior change, the commands run, and any test that could not be
run.  Keep test timeouts and fixture sizes bounded so the suite remains fast
and reproducible on ordinary CI runners.
