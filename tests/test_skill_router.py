from edastack.engine import Engine
from edastack.settings import Settings
from edastack.skill_router import build_tools, route, route_preferring


SKILLS = [
    {"name": "analog-simulation", "description": "sim corners ac transient", "examples": [], "stage": "maestro_measurements"},
    {"name": "layout-check", "description": "layout drc lvs", "examples": [], "stage": "pv_pex_postsim"},
]


def test_named_skill_wins_without_scoring():
    for query in ("/layout-check please", "use the layout-check skill", "使用 layout-check 技能", "@layout-check"):
        res = route(query, SKILLS)
        assert res["outcome"] == "named_skill"
        assert res["selected"] == "layout-check"
    assert route("/unknown-skill", SKILLS)["selected"] is None
    assert route(
        "/flexLogSummary",
        [{"name": "flex-log-summary", "description": "License usage", "aliases": ["flexLogSummary"]}],
    )["selected"] == "flex-log-summary"


def test_lexical_bm25_matches_and_suppresses_embedding_warnings():
    decision = route("drc lvs layout", SKILLS)
    assert decision["outcome"] == "matched"
    assert decision["scoring"] == "lexical"
    assert decision["warnings"] == []
    assert decision["candidates"][0]["name"] == "layout-check"
    assert route("zzz_no_such_unmatched_concept", SKILLS)["outcome"] == "insufficient_data"


def test_broad_catalog_and_stage_filtering():
    broad = route("all", SKILLS)
    assert broad["outcome"] == "matched"
    assert set(broad["catalog_by_stage"]) == {"maestro_measurements", "pv_pex_postsim"}

    staged = route("", SKILLS, stage="pv_pex_postsim")
    assert staged["outcome"] == "matched"
    assert [row["name"] for row in staged["candidates"]] == ["layout-check"]


def test_tool_routes_native_project_skills_bilingually(tmp_path):
    root = Settings().root
    cfg = Settings(root=root, data_dir=tmp_path, api_token="test-only-token")
    from edastack.cadence_assets import AssetStore

    built = build_tools(cfg, store=AssetStore(root))
    assert [tool.name for tool in built] == ["skill_search"]
    assert built[0].public is True
    engine = Engine(cfg, built)
    try:
        job = engine.wait(engine.submit("skill_search", {"query": "运放前仿测量相位裕度与增益裕度"})["id"])
        data = job["observation"]["data"]
        assert data["scoring"] == "lexical"
        assert data["warnings"] == []
        assert data["outcome"] == "matched"
        assert data["candidates"]
        assert all(row["source"] == "project" for row in data["candidates"])
        assert any(row["name"] == "maestro-measurement-formulas" for row in data["candidates"])
    finally:
        engine.close()


def test_optional_imported_overlay_still_honored_before_general_fallback():
    skills = [
        {"name": "analog-simulation", "description": "run spectre simulation of analog circuits"},
        {"name": "custom-maestro-overlay", "description": "run custom user simulation in maestro"},
        {"name": "analog-copilot", "description": "search knowledge documents and workflows"},
    ]
    imported = {"custom-maestro-overlay"}
    first = route_preferring("run custom user simulation", skills, imported)
    assert first["candidates"][0]["name"] == "custom-maestro-overlay"
    assert [row["name"] for row in route_preferring("knowledge documents", skills, imported)["candidates"]] == ["analog-copilot"]
    assert route_preferring("/analog-simulation please", skills, imported)["selected"] == "analog-simulation"
