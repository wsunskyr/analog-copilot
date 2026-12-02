"""Ensure plain pytest runs cleanly from any checkout or worktree without PYTHONPATH hacks."""
from __future__ import annotations

from pathlib import Path
import sys


_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
elif sys.path[0] != _REPO_ROOT:
    sys.path.remove(_REPO_ROOT)
    sys.path.insert(0, _REPO_ROOT)
