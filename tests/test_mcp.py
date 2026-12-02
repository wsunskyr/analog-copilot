from fastapi.testclient import TestClient

from edastack.app import create_app
from edastack.contracts import Observation, ToolDefinition
from edastack.settings import Settings
import json


def test_real_mcp_initialize_discovery_and_error_semantics(tmp_path):
    definition = ToolDefinition("measured_check", "Synthetic fixture for protocol tests",
        {"type": "object", "properties": {"accept": {"type": "boolean"}}, "required": ["accept"], "additionalProperties": False},
        lambda args, ctx: Observation(summary="Completed measurement", verification_status="passed" if args["accept"] else "failed", evidence_level="synthetic"))
    cfg = Settings(root=tmp_path, api_token="test-token")
    app = create_app(cfg, [definition])
    with TestClient(app) as client:
        client.headers.update({"Authorization": "Bearer test-token", "Accept": "application/json, text/event-stream"})
        def rpc(method, params, ident=1):
            reply = client.post("/mcp/", json={"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
            assert reply.status_code == 200, reply.text
            return reply.json()
        init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "regression", "version": "1"}})
        assert init["result"]["serverInfo"]["name"] == "analog-copilot"
        listing = rpc("tools/list", {})
        assert "measured_check" in [tool["name"] for tool in listing["result"]["tools"]]
        workflow_stage = next(tool for tool in listing["result"]["tools"] if tool["name"] == "workflow_stage")
        assert "_execution" in workflow_stage["inputSchema"]["properties"]
        stage = rpc("tools/call", {"name": "workflow_stage", "arguments": {
            "op": "status", "schema_version": 1, "session_id": "stage_session", "_execution": {"run_id": "stage_run"},
        }})["result"]["structuredContent"]
        assert stage["run_id"] == "stage_run" and stage["tool"] == "workflow_stage"
        bad = rpc("tools/call", {"name": "measured_check", "arguments": {"accept": "yes"}})
        assert bad["result"]["isError"] is True
        failed_design = rpc("tools/call", {"name": "measured_check", "arguments": {"accept": False}})
        assert failed_design["result"]["isError"] is False
        assert failed_design["result"]["structuredContent"]["observation"]["verification_status"] == "failed"
        knowledge = client.post("/api/aai/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert all(t["name"] != "measured_check" for t in knowledge.json()["result"]["tools"])


def test_mcp_resume_requires_and_preserves_original_run(tmp_path):
    (tmp_path / "workflows").mkdir()
    (tmp_path / "workflows" / "fixture.json").write_text(json.dumps({"steps": [{"id": "check", "tool": "measured_check", "arguments": {}}]}))
    count = []
    def check(args, ctx):
        count.append(1)
        return Observation(summary="checked", verification_status="passed", evidence_level="synthetic")
    definition = ToolDefinition("measured_check", "fixture", {"type": "object", "properties": {}, "additionalProperties": False}, check)
    with TestClient(create_app(Settings(root=tmp_path, api_token="test-token"), [definition])) as client:
        client.headers.update({"Authorization": "Bearer test-token", "Accept": "application/json, text/event-stream"})
        def call(args):
            return client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "workflow_run", "arguments": args}}).json()["result"]
        args = {"workflow": "fixture", "inputs": {}, "_execution": {"run_id": "mcp_original"}}
        assert not call(args)["isError"]
        assert not call(dict(args, resume=True))["isError"]
        assert len(count) == 1
        assert call({"workflow": "fixture", "inputs": {}, "resume": True})["isError"]
        assert len(count) == 1


def test_mcp_policy_filters_discovery_and_receipt_control(tmp_path):
    from edastack.tool_policy import ToolPolicy
    app = create_app(Settings(root=tmp_path, api_token="fixture"), [])
    app.state.engine.policy = ToolPolicy(denied_names=["job_cancel"])
    with TestClient(app) as client:
        client.headers.update({"Authorization": "Bearer fixture", "Accept": "application/json, text/event-stream"})
        listing = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).json()
        assert "job_cancel" not in [tool["name"] for tool in listing["result"]["tools"]]
        denied = client.post("/mcp/", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "job_cancel", "arguments": {"job_id": "anything"}}}).json()
        assert denied["result"]["isError"] is True
        assert "denied" in denied["result"]["structuredContent"]["error"]


def test_knowledge_mcp_exposes_unified_kb_and_skill_tools(tmp_path):
    cfg = Settings(root=tmp_path, api_token="test-token", virtuoso_bridge_mcp=False)
    app = create_app(cfg, definitions=None)
    with TestClient(app) as client:
        client.headers.update({"Authorization": "Bearer test-token", "Accept": "application/json, text/event-stream"})
        knowledge = client.post("/api/aai/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert knowledge.status_code == 200, knowledge.text
        names = {t["name"] for t in knowledge.json()["result"]["tools"]}
        assert {
            "eda_kb_search",
            "eda_kb_read",
            "skill_search",
            "skill_read",
            "eda_state_card",
            "eda_prompt_status",
        } <= names
        assert "eda_preflight" not in names

