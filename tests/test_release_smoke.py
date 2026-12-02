"""Out-of-the-box release acceptance tests for Analog Copilot v1.0.

Verifies zero-PDK startup, MCP 24-tool and resource discovery, 44 PDK-neutral
Schema v2 topology skeletons, 4-Harness attachment planning, OpenAPI parity,
and compliance audit hygiene without commercial EDA licenses or bundled PDKs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from fastapi.testclient import TestClient

from edastack.app import create_app
from edastack.settings import Settings
from edastack.topology_library import TopologyLibrary
from scripts import ci_open_smoke

ROOT = Path(__file__).resolve().parents[1]


def _cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, "PYTHONPATH": str(ROOT), **(env or {})}
    return subprocess.run(
        [sys.executable, "-B", "-m", "edastack.cli", *args],
        cwd=ROOT,
        env=merged,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )


def test_open_smoke_script_passes_end_to_end():
    report = ci_open_smoke.run()
    assert report["offline"] is True
    assert report["passed"] is True, json.dumps(report, indent=2)
    assert report["checks"]["fastapi_mcp"]["mcp_tool_count"] == 24
    assert report["checks"]["fastapi_mcp"]["skill_read_ok"] is True
    assert report["checks"]["fastapi_mcp"]["forbidden_tools"] == []
    assert report["checks"]["topology_catalog"]["v2_skeleton_count"] >= 44
    assert report["checks"]["git_snapshot"]["passed"] is True
    assert report["checks"]["compliance"]["passed"] is True


def test_zero_pdk_cold_start_status_and_mcp_surface(tmp_path, monkeypatch):
    empty_home = tmp_path / "home"
    empty_home.mkdir()
    empty_pdk = tmp_path / "empty_pdk"
    empty_pdk.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("ANALOG_COPILOT_HOME", str(empty_home / ".analog-copilot"))
    monkeypatch.setenv("EDASTACK_PDK_CONFIG_DIR", str(empty_pdk))
    monkeypatch.setenv("EDASTACK_CONFIG", str(tmp_path / "nonexistent.json"))
    monkeypatch.setenv("ANALOG_COPILOT_CONFIG", str(tmp_path / "nonexistent.json"))

    status = _cli(
        "status",
        "--offline",
        env={
            "HOME": str(empty_home),
            "ANALOG_COPILOT_HOME": str(empty_home / ".analog-copilot"),
            "EDASTACK_PDK_CONFIG_DIR": str(empty_pdk),
            "EDASTACK_CONFIG": str(tmp_path / "nonexistent.json"),
            "ANALOG_COPILOT_CONFIG": str(tmp_path / "nonexistent.json"),
        },
    )
    assert status.returncode == 0, status.stderr
    payload = json.loads(status.stdout)
    assert payload["deployment_mode"] == "local"
    assert payload["host_id"] == "local"
    assert payload["pdk_profiles"] == []
    assert "pdk_setup_hint" in payload

    settings = Settings(root=ROOT, data_dir=tmp_path / "runtime", api_token="test-only-token", virtuoso_bridge_mcp=False)
    app = create_app(settings)
    headers = {"Authorization": "Bearer test-only-token", "Accept": "application/json, text/event-stream"}
    with TestClient(app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        hdata = health.json()
        assert hdata["status"] == "alive"
        assert hdata["public_tools"] == 24
        assert hdata["pdk_profiles"] == []
        assert "pdk_setup_hint" in hdata

        tools_resp = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers=headers,
        )
        assert tools_resp.status_code == 200
        assert len(tools_resp.json()["result"]["tools"]) == 24

        topo_resp = client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "topology_search", "arguments": {"query": "opamp"}},
            },
            headers=headers,
        )
        assert topo_resp.status_code == 200
        assert "OPAMP_2STG_MILLER" in topo_resp.text


def test_topology_library_contains_44_pdk_neutral_v2_skeletons(tmp_path):
    lib = TopologyLibrary(data_dir=tmp_path / "topo_db", seed_dir=ROOT / "configs" / "topologies")
    result = lib.list_skeletons(query="", limit=100, compact=True)
    skeletons = result["items"]
    assert len(skeletons) >= 44
    names = {item["name"] for item in skeletons}
    assert {"OPAMP_2STG_MILLER", "OTA_FC", "BGR_REF", "LDO_REG", "RING_VCO"} <= names


def test_four_harness_attach_dry_run_and_parity_and_compliance(tmp_path):
    token_file = tmp_path / "api-token"
    token_file.write_text("fixture-token\n", encoding="utf-8")
    token_file.chmod(0o600)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    for harness in ("antigravity", "codex", "claude", "opencode"):
        res = _cli(
            "harness",
            "attach",
            harness,
            "--scope",
            "home",
            "--home-dir",
            str(fake_home),
            "--auth",
            "inline-loopback",
            "--token-file",
            str(token_file),
            "--dry-run",
        )
        assert res.returncode == 0, f"{harness}: {res.stdout}\n{res.stderr}"

    parity = _cli("parity-check", "--check")
    assert parity.returncode == 0, parity.stdout + parity.stderr

    compliance = _cli("compliance-check", "--check")
    assert compliance.returncode == 0, compliance.stdout + compliance.stderr


def test_missing_virtuoso_bridge_returns_actionable_install_hint(tmp_path, monkeypatch):
    import pytest

    from edastack import compliance_audit
    from edastack.virtuoso import gui_attached, transport

    for mod in list(sys.modules):
        if mod == "virtuoso_bridge" or mod.startswith("virtuoso_bridge."):
            monkeypatch.delitem(sys.modules, mod, raising=False)
    monkeypatch.setitem(sys.modules, "virtuoso_bridge", None)
    monkeypatch.setitem(sys.modules, "virtuoso_bridge.env", None)
    monkeypatch.setitem(sys.modules, "virtuoso_bridge.profile", None)

    with pytest.raises(transport.NotConfigured) as exc_info:
        transport._load_environment(None)
    assert "Arcadia-1/virtuoso-bridge-lite" in str(exc_info.value)
    assert 'pip install -e ".[virtuoso]"' in str(exc_info.value)

    result = gui_attached._perform(
        {"operation": "query", "query": "version", "timeout_seconds": 5},
        tmp_path,
    )
    assert result["execution_status"] == "not_run"
    assert result["data"]["request_sent"] is False
    assert "Arcadia-1/virtuoso-bridge-lite" in result["summary"]

    # Official upstream attribution URL is allowed; bare local checkout paths stay blocked.
    allowed = list(
        compliance_audit._content_findings(
            "README.md",
            "See https://github.com/Arcadia-1/virtuoso-bridge-lite (MIT License).\n",
        )
    )
    assert allowed == []
    blocked = list(
        compliance_audit._content_findings(
            "notes.txt",
            "local checkout at /opt/work/virtuoso-bridge-" + "lite/src\n",
        )
    )
    assert any(rule == "public_residual_leak" for rule, _line in blocked)
