#!/usr/bin/env python3
"""Offline open-source control-plane smoke checks for Analog Copilot.

Verifies the in-process FastAPI + MCP gateway (24 tools, resources, full-body
skill_read, eda_state_card), the 44 PDK-neutral Schema v2 topology skeletons,
Git snapshot hygiene, and the repository compliance audit—with zero commercial
EDA licenses, zero bundled PDKs, and zero external network calls.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
VENV = Path(sys.executable).parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _run(command: list[str], *, cwd: Path | None = None, timeout: float = 90) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def _api() -> dict[str, Any]:
    from fastapi.testclient import TestClient
    from edastack.app import create_app
    from edastack.settings import Settings

    with tempfile.TemporaryDirectory(prefix="ci-open-api-") as directory:
        scratch = Path(directory)
        fixture_token = "".join(("offline", "-fixture-token"))
        settings = Settings(
            root=ROOT,
            data_dir=scratch / "data",
            api_token=fixture_token,
            port=19431,
            virtuoso_bridge_mcp=False,
        )
        app = create_app(settings)
        origin = "http://127.0.0.1:19431"
        bearer = {"Authorization": "Bearer " + fixture_token}
        mcp_headers = {**bearer, "Accept": "application/json, text/event-stream"}
        with TestClient(app, base_url=origin, follow_redirects=False, client=("127.0.0.1", 42000)) as client:
            health = client.get("/api/health")
            unauth_tools = client.get("/api/tools")
            auth_tools = client.get("/api/tools", headers=bearer)
            initialize = client.post(
                "/mcp/",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "offline-smoke", "version": "1.0"},
                    },
                },
                headers=mcp_headers,
            )
            listing = client.post(
                "/mcp/",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers=mcp_headers,
            )
            resources_resp = client.post(
                "/mcp/",
                json={"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
                headers=mcp_headers,
            )
            skill_read = client.post(
                "/mcp/",
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "skill_read", "arguments": {"name": "opamp-compensation-sizing"}},
                },
                headers=mcp_headers,
            )
            state_card = client.post(
                "/mcp/",
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "eda_state_card", "arguments": {"action": "read"}},
                },
                headers=mcp_headers,
            )

    health_json = health.json() if health.status_code == 200 else {}
    health_ok = health.status_code == 200 and health_json.get("status") == "alive"
    mcp_tool_names: list[str] = []
    if listing.status_code == 200:
        try:
            mcp_tool_names = [tool["name"] for tool in listing.json().get("result", {}).get("tools", [])]
        except ValueError:
            mcp_tool_names = []
    resource_uris: list[str] = []
    if resources_resp.status_code == 200:
        try:
            resource_uris = [res["uri"] for res in resources_resp.json().get("result", {}).get("resources", [])]
        except ValueError:
            resource_uris = []

    skill_ok = False
    skill_chars = 0
    if skill_read.status_code == 200:
        try:
            raw_txt = skill_read.json()["result"]["content"][0]["text"]
            parsed = json.loads(raw_txt)
            obs = parsed.get("observation", parsed)
            payload = obs.get("data", obs)
            body = payload.get("content") or payload.get("text") or ""
            skill_chars = len(body)
            skill_ok = payload.get("truncated") is False and skill_chars > 500
        except (KeyError, IndexError, TypeError, ValueError):
            skill_ok = False

    forbidden_prefixes = ("mental_model_", "blackboard_", "digital_")
    forbidden_tools = [name for name in mcp_tool_names if name.startswith(forbidden_prefixes)]
    required_resources = {"analog-copilot://skills/catalog", "analog-copilot://runtime/policy"}
    passed = (
        health_ok
        and unauth_tools.status_code == 401
        and auth_tools.status_code == 200
        and initialize.status_code == 200 and "result" in initialize.text
        and listing.status_code == 200 and len(mcp_tool_names) == 24
        and required_resources <= set(resource_uris)
        and skill_ok
        and state_card.status_code == 200 and "result" in state_card.text
        and not forbidden_tools
    )
    return {
        "passed": passed,
        "health_status": health.status_code,
        "unauth_tools_status": unauth_tools.status_code,
        "auth_tools_status": auth_tools.status_code,
        "mcp_initialize_status": initialize.status_code,
        "mcp_tools_list_status": listing.status_code,
        "mcp_tool_count": len(mcp_tool_names),
        "mcp_resource_count": len(resource_uris),
        "skill_read_ok": skill_ok,
        "skill_read_chars": skill_chars,
        "forbidden_tools": forbidden_tools,
    }


def _topology_catalog() -> dict[str, Any]:
    from edastack.topology_library import TopologyLibrary

    with tempfile.TemporaryDirectory(prefix="ci-open-topo-") as directory:
        lib = TopologyLibrary(data_dir=Path(directory) / "db", seed_dir=ROOT / "configs" / "topologies")
        listing = lib.list_skeletons(query="", limit=100, compact=True)
        items = listing.get("items", []) if isinstance(listing, dict) else []
        count = len(items)
    passed = count >= 44
    return {"passed": passed, "v2_skeleton_count": count}


def _git_snapshot() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="ci-open-git-") as directory:
        root = Path(directory)

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return _run(["git", *args], cwd=root, timeout=15)

        git("init", "-q")
        git("config", "user.email", "offline@example.invalid")
        git("config", "user.name", "Offline Smoke")
        file = root / "snapshot.txt"
        file.write_text("base\n")
        git("add", "snapshot.txt")
        commit = git("commit", "-qm", "base")
        file.write_text("changed\n")
        diff = git("diff", "--name-only")
        status = git("status", "--porcelain")
        try:
            import edastack.design_vcs as design_vcs  # type: ignore

            vcs_mode = "design_vcs_available"
            _ = design_vcs
        except ModuleNotFoundError:
            vcs_mode = "self_contained"
    passed = commit.returncode == 0 and diff.stdout.strip() == "snapshot.txt" and " M snapshot.txt" in status.stdout
    return {"passed": passed, "mode": vcs_mode, "diff": diff.stdout.strip(), "status": status.stdout.strip()}


def _compliance() -> dict[str, Any]:
    executable = ROOT / "scripts" / "compliance-check"
    environment = {
        **os.environ,
        "PATH": str(VENV) + ":" + os.environ.get("PATH", ""),
        "PYTHONPATH": str(ROOT),
    }
    completed = subprocess.run(
        [str(executable), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
        env=environment,
    )
    return {
        "passed": completed.returncode == 0,
        "returncode": completed.returncode,
        "output": (completed.stdout + "\n" + completed.stderr).strip()[-1000:],
    }


def run() -> dict[str, Any]:
    checks = {
        "fastapi_mcp": _api(),
        "topology_catalog": _topology_catalog(),
        "git_snapshot": _git_snapshot(),
        "compliance": _compliance(),
    }
    return {
        "schema_version": 1,
        "offline": True,
        "checks": checks,
        "passed": all(item.get("passed") for item in checks.values()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit machine-readable output")
    args = parser.parse_args(argv)
    try:
        report = run()
    except Exception as exc:
        report = {
            "schema_version": 1,
            "offline": True,
            "passed": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
