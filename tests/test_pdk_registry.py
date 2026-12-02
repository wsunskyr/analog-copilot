"""PDK registry Schema v2 validation, zero-PDK safety, and layered override tests."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

from jsonschema import Draft202012Validator
import pytest

from edastack import maestro_setup as ms, virtuoso_vxl_pv as vp
from edastack.pdk_registry import (
    DEFAULT_PDK_DIR,
    _validate_config,
    get_pdk_config,
    get_pv_config,
    list_pdks,
    load_pdk_registry,
)

TEMPLATE_PATH = DEFAULT_PDK_DIR / "foundry_example.json.example"
SCHEMA_V2_PATH = DEFAULT_PDK_DIR / "schema_v2.json"


def _load_template(pdk_id: str = "my_process") -> dict:
    cfg = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
    cfg["pdk_id"] = pdk_id
    return cfg


def test_example_pdk_template_matches_schema_v2_and_registry_validator():
    schema = json.loads(SCHEMA_V2_PATH.read_text(encoding="utf-8"))
    example = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(example)
    _validate_config(example)
    assert example["pdk_id"] == "foundry_example"


def test_zero_pdk_environment_is_safe_and_actionable(tmp_path, monkeypatch):
    empty_pdk = tmp_path / "empty_pdk"
    empty_pdk.mkdir()
    shutil.copy2(SCHEMA_V2_PATH, empty_pdk / "schema_v2.json")
    shutil.copy2(TEMPLATE_PATH, empty_pdk / "foundry_example.json.example")
    monkeypatch.setenv("ANALOG_COPILOT_HOME", str(tmp_path / "home_cfg"))
    monkeypatch.delenv("EDASTACK_PDK_CONFIG_DIR", raising=False)

    assert load_pdk_registry(empty_pdk, allow_empty=True) == {}
    assert list_pdks(empty_pdk) == []
    with pytest.raises(ValueError, match=r"~/.analog-copilot/pdk"):
        get_pdk_config("unconfigured_pdk", empty_pdk)


def test_user_override_pdk_is_visible_to_adapters(tmp_path, monkeypatch):
    pdk_dir = tmp_path / "pdk"
    pdk_dir.mkdir()
    cfg = _load_template("synthetic_65")
    cfg["oa_tech_lib"] = "syntheticTech"
    cfg["layermap"] = "/opt/pdk/synthetic/layout.map"
    cfg["spectre"]["model_file"] = "/opt/pdk/synthetic/models.scs"
    for entry in cfg["spectre"]["corner_includes"].values():
        for inc in entry["includes"]:
            inc["model_file"] = "/opt/pdk/synthetic/models.scs"
    (pdk_dir / "synthetic_65.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    monkeypatch.setenv("EDASTACK_PDK_CONFIG_DIR", str(pdk_dir))
    assert list_pdks() == ["synthetic_65"]
    loaded = get_pdk_config("synthetic_65")
    assert len(loaded["config_sha256"]) == 64
    assert vp.PDK_PV_CONFIG["synthetic_65"]["layermap"] == "/opt/pdk/synthetic/layout.map"
    assert ms.PDK_PRESETS["synthetic_65"]["model_file"] == "/opt/pdk/synthetic/models.scs"
    assert set(get_pv_config("synthetic_65")["availability"]) == set(loaded["supported_stacks"])

    target = {"pdk": "synthetic_65", "lib": "WORK_LIB", "cell": "amp_core"}
    setup = ms.validate({**target, "tests": [{"name": "dc", "analyses": {"dc": {}}}]})
    assert setup["model_file"] == "/opt/pdk/synthetic/models.scs"
    assert setup["config_sha256"] == loaded["config_sha256"]


def test_registry_rejects_path_traversal_and_readonly_scratch(tmp_path):
    bad_traversal = _load_template("bad_trav")
    bad_traversal["layermap"] = "/opt/pdk/../../etc/passwd"
    with pytest.raises(ValueError, match=r"\.\."):
        _validate_config(bad_traversal)

    bad_scratch = _load_template("bad_scratch")
    bad_scratch["layermap"] = "/opt/pdk/work/temp.map"
    with pytest.raises(ValueError, match=r"writable scratch"):
        _validate_config(bad_scratch)

    dup_dir = tmp_path / "dup"
    dup_dir.mkdir()
    (dup_dir / "dup.json").write_text('{"pdk_id": "a", "pdk_id": "b"}', encoding="utf-8")
    with pytest.raises(ValueError, match=r"duplicate JSON key"):
        load_pdk_registry(dup_dir)
