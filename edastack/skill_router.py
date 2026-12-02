"""Zero-vector progressive-disclosure skill router for Analog Copilot.

Routes Chinese, English, and mixed analog IC requests using pure lexical BM25,
built-in bilingual domain synonym expansion across all 7 analog workflow stages,
explicit stage filtering, and structured catalog browsing. No embedding runtime
or ONNX/vector dependency is loaded during skill routing.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
from threading import Lock
import unicodedata

from .contracts import Observation, ToolDefinition
from .knowledge import _tokens
from .skill_registry import SkillRegistry, default_skill_roots

RRF_K = 60
BASE_BOOST = 0.05
BM25_K1, BM25_B = 1.5, 0.75

STAGES = (
    "architecture_sizing",
    "schematic_testbench",
    "maestro_measurements",
    "simulation_debug",
    "pvt_mc_verification",
    "layout_matching_vxl",
    "pv_pex_postsim",
    "general",
)
_STAGE_ORDER = {stage: idx for idx, stage in enumerate(STAGES)}

# Mapping from the 7 canonical analog pipeline stage names to SKILL.md stage tags
# and preferred stage-leading skills so skill_search(stage=...) works seamlessly.
_PIPELINE_STAGE_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "schematic": {
        "stages": ("schematic", "schematic_testbench", "architecture_sizing"),
        "preferred_skills": (
            "schematic-cdf-pitfalls",
            "schematic-connectivity-audit",
            "schematic-layout-craftsmanship",
            "analog-testbench-stimulus",
            "ams-behavioral-binding",
        ),
    },
    "pre_sim": {
        "stages": (
            "pre_sim",
            "pre-sim",
            "maestro_measurements",
            "simulation_debug",
            "pvt_mc_verification",
            "maestro_spectre",
            "verification_signoff",
            "sizing_optimization",
            "ams_mixed_signal",
        ),
        "preferred_skills": (
            "maestro-measurement-formulas",
            "dcop-headroom-audit",
            "maestro-error-triage",
            "spectre-convergence-debug",
            "pvt-corner-closure",
        ),
    },
    "layout": {
        "stages": ("layout", "layout_matching_vxl", "layout_vxl"),
        "preferred_skills": (
            "analog-matching-constraints",
            "modgen-common-centroid",
            "vxl-connectivity-flightlines",
            "diffusion-abutment-chaining",
            "guardring-substrate-isolation",
        ),
    },
    "drc": {
        "stages": ("drc", "pv_pex_postsim", "pv_signoff"),
        "preferred_skills": ("calibre-drc-triage",),
    },
    "lvs": {
        "stages": ("lvs", "pv_pex_postsim", "pv_signoff"),
        "preferred_skills": ("calibre-lvs-debug",),
    },
    "pex": {
        "stages": ("pex", "pv_pex_postsim", "pv_signoff"),
        "preferred_skills": ("dspf-parasitic-integrity", "postlayout-degradation-closure"),
    },
    "post_sim": {
        "stages": (
            "post_sim",
            "post-sim",
            "pv_pex_postsim",
            "pv_signoff",
            "maestro_spectre",
            "maestro_measurements",
        ),
        "preferred_skills": ("postlayout-degradation-closure", "dspf-parasitic-integrity"),
    },
}
_PIPELINE_STAGE_ALIASES["pre-sim"] = _PIPELINE_STAGE_ALIASES["pre_sim"]
_PIPELINE_STAGE_ALIASES["post-sim"] = _PIPELINE_STAGE_ALIASES["post_sim"]

_CAMEL_PART_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+")
_SKILL_WORD_RE = re.compile(r"[\u3400-\u9fff]+|[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)*|[^\W\u3400-\u9fff]+")


def _skill_tokens(text: str) -> list[str]:
    """Tokenize queries/docs while preserving full tokens and splitting snake_case, kebab-case, and camelCase."""
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    tokens: list[str] = []
    for raw_word in _SKILL_WORD_RE.findall(normalized):
        if re.fullmatch(r"[\u3400-\u9fff]+", raw_word):
            tokens.extend(raw_word)
            tokens.extend(raw_word[i:i + 2] for i in range(len(raw_word) - 1))
            continue
        emitted: list[str] = []
        full = raw_word.lower()
        emitted.append(full)
        # Split on underscores and hyphens (e.g., stb_margin -> stb, margin)
        for seg in re.split(r"[_-]+", raw_word):
            if not seg:
                continue
            seg_lower = seg.lower()
            if seg_lower not in emitted:
                emitted.append(seg_lower)
            # Split camelCase / PascalCase transitions (e.g., calcVal -> calc, val)
            # without breaking short alphanumeric IDs like W7 or M1 into 1-char noise.
            camel_parts = _CAMEL_PART_RE.findall(seg)
            if len(camel_parts) > 1:
                for camel in camel_parts:
                    camel_lower = camel.lower()
                    if len(camel_lower) >= 2 and camel_lower not in emitted:
                        emitted.append(camel_lower)
        tokens.extend(emitted)
    return tokens

_BROAD_QUERIES = frozenset({
    "",
    "*",
    "all",
    "catalog",
    "list",
    "skills",
    "模拟闭环",
    "全流程",
    "全部",
    "目录",
    "技能",
    "技能目录",
})

NAMED = re.compile(
    r"(?:^|\s)(?:/|@)([a-z0-9]+(?:-[a-z0-9]+)*)\b"
    r"|\buse\s+(?:the\s+)?([a-z0-9]+(?:-[a-z0-9]+)*)\s+skill\b"
    r"|使用\s*([a-z0-9]+(?:-[a-z0-9]+)*)\s*(?:技能|skill)",
    re.I,
)

_CJK = r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]"

ALIAS_PATH = Path(__file__).resolve().parents[1] / "configs/skills/bilingual_skill_aliases.json"

# Legacy retired vendor/ViraStack skill names redirected to clean-room native skills and MCP tools.
_LEGACY_SKILL_REDIRECTS: dict[str, dict[str, str]] = {
    # Schematic & symbol authoring
    "vse-place-instances": {
        "replacement_skill": "schematic-cdf-pitfalls",
        "recommended_mcp_tool": "virtuoso_schematic_draw",
        "note": "Retired schematic placement skill; use schematic-cdf-pitfalls with virtuoso_schematic_draw.",
    },
    "vse-grid-guidelines": {
        "replacement_skill": "schematic-cdf-pitfalls",
        "recommended_mcp_tool": "virtuoso_schematic_draw",
        "note": "Retired schematic grid skill; use schematic-cdf-pitfalls with virtuoso_schematic_draw.",
    },
    "vse-edit-properties": {
        "replacement_skill": "schematic-cdf-pitfalls",
        "recommended_mcp_tool": "virtuoso_schematic_draw",
        "note": "Retired CDF property editing skill; use schematic-cdf-pitfalls with virtuoso_schematic_draw.",
    },
    "vse-modify-schematic-wiring": {
        "replacement_skill": "schematic-connectivity-audit",
        "recommended_mcp_tool": "virtuoso_schematic_draw",
        "note": "Retired schematic wiring skill; use schematic-connectivity-audit with virtuoso_schematic_draw.",
    },
    "vse-fix-check-issues": {
        "replacement_skill": "schematic-connectivity-audit",
        "recommended_mcp_tool": "virtuoso_schematic_draw",
        "note": "Retired schematic check/fix skill; use schematic-connectivity-audit with virtuoso_schematic_draw.",
    },
    "vse-check": {
        "replacement_skill": "schematic-connectivity-audit",
        "recommended_mcp_tool": "virtuoso_schematic_draw",
        "note": "Retired schematic check skill; use schematic-connectivity-audit with virtuoso_schematic_draw.",
    },
    "vse-pin-location": {
        "replacement_skill": "schematic-connectivity-audit",
        "recommended_mcp_tool": "virtuoso_schematic_draw",
        "note": "Retired schematic pin location skill; use schematic-connectivity-audit with virtuoso_schematic_draw.",
    },
    "vse-generate-symbol-from-cellview": {
        "replacement_skill": "schematic-connectivity-audit",
        "recommended_mcp_tool": "virtuoso_schematic_draw",
        "note": "Retired symbol generation skill; use schematic-connectivity-audit with virtuoso_schematic_draw.",
    },
    # Physical verification, PEX & reliability
    "ipegasus-drc": {
        "replacement_skill": "calibre-drc-triage",
        "recommended_mcp_tool": "virtuoso_pv",
        "note": "Retired DRC skill; use calibre-drc-triage with virtuoso_pv.",
    },
    "ipegasus-lvs": {
        "replacement_skill": "calibre-lvs-debug",
        "recommended_mcp_tool": "virtuoso_pv",
        "note": "Retired LVS skill; use calibre-lvs-debug with virtuoso_pv.",
    },
    "idspf-integrity-checker": {
        "replacement_skill": "dspf-parasitic-integrity",
        "recommended_mcp_tool": "virtuoso_pv",
        "note": "Retired DSPF checker skill; use dspf-parasitic-integrity with virtuoso_pv.",
    },
    "voltusxfi-run-analysis": {
        "replacement_skill": "electrical-assertions-signoff",
        "recommended_mcp_tool": "virtuoso_pv",
        "note": "Retired EM/IR analysis skill; use electrical-assertions-signoff with virtuoso_pv.",
    },
    # Maestro, Spectre, sizing & verification
    "maestro-setup": {
        "replacement_skill": "analog-testbench-stimulus",
        "recommended_mcp_tool": "virtuoso_maestro",
        "note": "Retired Maestro setup skill; use analog-testbench-stimulus with virtuoso_maestro.",
    },
    "maestro-simulation": {
        "replacement_skill": "maestro-measurement-formulas",
        "recommended_mcp_tool": "virtuoso_maestro",
        "note": "Retired Maestro simulation skill; use maestro-measurement-formulas with virtuoso_maestro.",
    },
    "maestro-window": {
        "replacement_skill": "maestro-measurement-formulas",
        "recommended_mcp_tool": "virtuoso_maestro",
        "note": "Retired Maestro window skill; use maestro-measurement-formulas with virtuoso_maestro.",
    },
    "maestro-create-measurement": {
        "replacement_skill": "maestro-measurement-formulas",
        "recommended_mcp_tool": "virtuoso_maestro",
        "note": "Retired measurement creation skill; use maestro-measurement-formulas with virtuoso_maestro.",
    },
    "maestro-calcval-expression": {
        "replacement_skill": "maestro-calcval-cross-test",
        "recommended_mcp_tool": "virtuoso_maestro",
        "note": "Retired calcVal expression skill; use maestro-calcval-cross-test with virtuoso_maestro.",
    },
    "maestro-calcval-debug": {
        "replacement_skill": "maestro-calcval-cross-test",
        "recommended_mcp_tool": "virtuoso_maestro",
        "note": "Retired calcVal debug skill; use maestro-calcval-cross-test with virtuoso_maestro.",
    },
    "maestro-montecarlo": {
        "replacement_skill": "montecarlo-mismatch-yield",
        "recommended_mcp_tool": "verification_mc",
        "note": "Retired Monte Carlo skill; use montecarlo-mismatch-yield with verification_mc.",
    },
    "maestro-polo": {
        "replacement_skill": "pvt-corner-closure",
        "recommended_mcp_tool": "verification_pvt",
        "note": "Retired corner/POLO skill; use pvt-corner-closure with verification_pvt.",
    },
    "wdb-analysis": {
        "replacement_skill": "maestro-measurement-formulas",
        "recommended_mcp_tool": "virtuoso_maestro",
        "note": "Retired waveform database analysis skill; use maestro-measurement-formulas with virtuoso_maestro.",
    },
    "spectre-tran-convergence-debug": {
        "replacement_skill": "spectre-convergence-debug",
        "recommended_mcp_tool": "virtuoso_maestro",
        "note": "Retired transient convergence skill; use spectre-convergence-debug with virtuoso_maestro.",
    },
    "spectre-leakage-debug": {
        "replacement_skill": "leakage-power-debug",
        "recommended_mcp_tool": "verification_dcop",
        "note": "Retired leakage debug skill; use leakage-power-debug with verification_dcop.",
    },
    "device-characterization": {
        "replacement_skill": "gmid-device-characterization",
        "recommended_mcp_tool": "virtuoso_maestro",
        "note": "Retired device characterization skill; use gmid-device-characterization with virtuoso_maestro.",
    },
    # Layout, matching & VXL
    "modgen-generation": {
        "replacement_skill": "modgen-common-centroid",
        "recommended_mcp_tool": "virtuoso_vxl",
        "note": "Retired Modgen skill; use modgen-common-centroid with virtuoso_vxl.",
    },
    "vfp-set-array-pattern": {
        "replacement_skill": "modgen-common-centroid",
        "recommended_mcp_tool": "virtuoso_vxl",
        "note": "Retired array pattern skill; use modgen-common-centroid with virtuoso_vxl.",
    },
    "vxl-abutment-chaining": {
        "replacement_skill": "diffusion-abutment-chaining",
        "recommended_mcp_tool": "virtuoso_vxl",
        "note": "Retired VXL abutment skill; use diffusion-abutment-chaining with virtuoso_vxl.",
    },
    "vxl-check-layout-connectivity": {
        "replacement_skill": "vxl-connectivity-flightlines",
        "recommended_mcp_tool": "virtuoso_vxl",
        "note": "Retired VXL connectivity skill; use vxl-connectivity-flightlines with virtuoso_vxl.",
    },
    "vxl-binder-status": {
        "replacement_skill": "vxl-connectivity-flightlines",
        "recommended_mcp_tool": "virtuoso_vxl",
        "note": "Retired VXL binder status skill; use vxl-connectivity-flightlines with virtuoso_vxl.",
    },
    "vxl-generate-layout-from-schematic": {
        "replacement_skill": "vxl-connectivity-flightlines",
        "recommended_mcp_tool": "virtuoso_vxl",
        "note": "Retired VXL generate-from-source skill; use vxl-connectivity-flightlines with virtuoso_vxl.",
    },
    "vxl-place-like-schematic": {
        "replacement_skill": "analog-matching-constraints",
        "recommended_mcp_tool": "virtuoso_vxl",
        "note": "Retired VXL place-like-schematic skill; use analog-matching-constraints with virtuoso_vxl.",
    },
    "ci-modify-constraints": {
        "replacement_skill": "analog-matching-constraints",
        "recommended_mcp_tool": "virtuoso_vxl",
        "note": "Retired constraint editing skill; use analog-matching-constraints with virtuoso_vxl.",
    },
    "apr-mature-flow": {
        "replacement_skill": "guardring-substrate-isolation",
        "recommended_mcp_tool": "virtuoso_vxl",
        "note": "Retired mature analog flow skill; use guardring-substrate-isolation with virtuoso_vxl.",
    },
    # AMS / Behavioral & retired meta skills
    "chipstack-rtl-analyzer": {
        "replacement_skill": "ams-behavioral-binding",
        "recommended_mcp_tool": "ams_bind",
        "note": "Retired RTL analyzer skill; use ams-behavioral-binding with ams_bind for mixed-signal view binding.",
    },
    "mim-spec": {
        "replacement_skill": "ams-behavioral-binding",
        "recommended_mcp_tool": "ams_bind",
        "note": "Retired MiM behavioral model skill; use ams-behavioral-binding with ams_bind.",
    },
    "mim-creating-initial-mimspec": {
        "replacement_skill": "ams-behavioral-binding",
        "recommended_mcp_tool": "ams_bind",
        "note": "Retired MiM spec creation skill; use ams-behavioral-binding with ams_bind.",
    },
    "mim-writing-mimspec": {
        "replacement_skill": "ams-behavioral-binding",
        "recommended_mcp_tool": "ams_bind",
        "note": "Retired MiM spec writing skill; use ams-behavioral-binding with ams_bind.",
    },
    "mim-simulating-mvs": {
        "replacement_skill": "ams-behavioral-binding",
        "recommended_mcp_tool": "ams_bind",
        "note": "Retired MVS simulation skill; use ams-behavioral-binding with ams_bind.",
    },
    "mim-pin-convention": {
        "replacement_skill": "ams-behavioral-binding",
        "recommended_mcp_tool": "ams_bind",
        "note": "Retired MiM pin convention skill; use ams-behavioral-binding with ams_bind.",
    },
    "mim-debugging": {
        "replacement_skill": "ams-behavioral-binding",
        "recommended_mcp_tool": "ams_bind",
        "note": "Retired MiM debugging skill; use ams-behavioral-binding with ams_bind.",
    },
    "ci-circuit-prospector": {
        "replacement_skill": "analog-copilot",
        "recommended_mcp_tool": "topology_search",
        "note": "Retired circuit prospector skill; use analog-copilot with topology_search.",
    },
    "eda-agentstack": {
        "replacement_skill": "analog-copilot",
        "recommended_mcp_tool": "eda_state_card",
        "note": "Renamed root skill; use analog-copilot.",
    },
    "eda-workflow": {
        "replacement_skill": "analog-copilot",
        "recommended_mcp_tool": "workflow_stage",
        "note": "Consolidated into analog-copilot workflows; use analog-copilot with workflow_stage.",
    },
    "eda-knowledge": {
        "replacement_skill": "analog-copilot",
        "recommended_mcp_tool": "eda_kb_search",
        "note": "Consolidated into unified KB; use analog-copilot with eda_kb_search.",
    },
}

# Clean-room canonical native skill synonyms resolved transparently on skill_read / skill_search.
_NATIVE_SKILL_SYNONYMS: dict[str, str] = {
    "maestro-measurement-expressions": "maestro-measurement-formulas",
    "maestro-measurements": "maestro-measurement-formulas",
    "maestro-expressions": "maestro-measurement-formulas",
    "schematic-testbench-architecture": "analog-testbench-stimulus",
    "schematic-testbench": "analog-testbench-stimulus",
    "analog-testbench": "analog-testbench-stimulus",
    "testbench-stimulus": "analog-testbench-stimulus",
    "virtuoso-cdf-pitfalls": "schematic-cdf-pitfalls",
    "cdf-pitfalls": "schematic-cdf-pitfalls",
    "schematic-organization": "schematic-layout-craftsmanship",
    "schematic-layout": "schematic-layout-craftsmanship",
    "schematic-craftsmanship": "schematic-layout-craftsmanship",
    "schematic-style": "schematic-layout-craftsmanship",
    "schematic-aesthetics": "schematic-layout-craftsmanship",
    "schematic-connectivity": "schematic-connectivity-audit",
    "lvs-debug": "calibre-lvs-debug",
    "drc-triage": "calibre-drc-triage",
    "calibre-drc": "calibre-drc-triage",
    "calibre-lvs": "calibre-lvs-debug",
    "dspf-integrity": "dspf-parasitic-integrity",
    "postlayout-degradation": "postlayout-degradation-closure",
    "post-layout-degradation": "postlayout-degradation-closure",
    "pvt-corners": "pvt-corner-closure",
    "montecarlo-yield": "montecarlo-mismatch-yield",
    "monte-carlo-mismatch-yield": "montecarlo-mismatch-yield",
    "dcop-audit": "dcop-headroom-audit",
    "dcop-headroom": "dcop-headroom-audit",
    "gmid-characterization": "gmid-device-characterization",
    "opamp-sizing": "opamp-compensation-sizing",
    "opamp-compensation": "opamp-compensation-sizing",
    "common-centroid": "modgen-common-centroid",
    "guardring-isolation": "guardring-substrate-isolation",
    "vxl-flightlines": "vxl-connectivity-flightlines",
    "vxl-auto-layout-routing": "vxl-connectivity-flightlines",
    "vxl-auto-routing": "vxl-connectivity-flightlines",
    "vxl-layout-routing": "vxl-connectivity-flightlines",
    "ams-binding": "ams-behavioral-binding",
}


def resolve_native_skill_synonym(name: str) -> str | None:
    """Return canonical native skill name for a known synonym, or None."""
    if not isinstance(name, str):
        return None
    return _NATIVE_SKILL_SYNONYMS.get(name.strip().casefold())


def _sanitize_query(query) -> tuple[str, bool]:
    """Strip NUL and control characters safely while distinguishing genuine empty/whitespace queries."""
    raw = str(query or "")
    had_non_ws = bool(raw.strip())
    cleaned = "".join(
        " "
        if (
            ch == "\x00"
            or (ord(ch) < 32 and ch not in "\t\n\r")
            or ord(ch) == 127
            or unicodedata.category(ch) in ("Cc", "Cf")
        )
        else ch
        for ch in raw
    )
    text = cleaned.strip()
    return text, (had_non_ws and not text)


# Built-in bilingual domain synonyms covering all 25 clean-room native analog skills.
_NATIVE_CONCEPTS: tuple[dict, ...] = (
    # Stage 1: architecture_sizing
    {
        "aliases": ["gm_id", "gm/id", "跨导效率", "器件表征", "表征", "id/w", "本征增益", "特征频率", "gmid"],
        "terms": "gmid device characterization gm id lookup fT ro sizing width length",
        "skills": ["gmid-device-characterization"],
    },
    {
        "aliases": ["运放", "运算放大器", "OTA", "米勒", "米勒补偿", "米勒补尝", "密勒补尝", "补偿", "调零电阻", "密勒", "opamp", "op-amp", "miller", "nulling resistor", "rz", "cc", "folded cascode", "折叠共源共栅"],
        "terms": "opamp OTA two-stage miller compensation Cc Rz nulling resistor pole zero slew rate sizing",
        "skills": ["opamp-compensation-sizing"],
    },
    {
        "aliases": ["带隙", "带隙基准", "BGR", "LDO", "低压差稳压器", "低压差稳压", "偏置", "基准源", "恒跨导", "bandgap", "band-gap", "low dropout", "ptat", "ctat", "bias generator"],
        "terms": "bandgap BGR LDO regulator bias PTAT CTAT startup temperature coefficient PSRR pass device",
        "skills": ["bandgap-ldo-bias-design"],
    },
    # Stage 2: schematic_testbench
    {
        "aliases": ["原理图", "CDF", "体端", "单指宽", "总宽", "指数量", "电容阵列", "MIM电容", "MIM阵列", "aryX", "aryY", "bulk", "fingers", "cdf parameter"],
        "terms": "schematic CDF pitfalls width fw fingers multiplier bulk body tie mimcap aryX aryY pcell",
        "skills": ["schematic-cdf-pitfalls"],
    },
    {
        "aliases": ["原理图美化", "原理图整理", "原理图排版", "原理图重绘", "原理图美观", "走线杂乱", "层次化拆分", "局部标签", "local_label_nets", "wire_policy", "schematic layout", "schematic organization", "schematic craftsmanship", "schematic aesthetics", "hierarchical schematic"],
        "terms": "schematic layout craftsmanship hierarchy subcell bias_gen compact grid row col signal flow symmetry local_label_nets wire_policy clean wiring testbench arrangement",
        "skills": ["schematic-layout-craftsmanship"],
    },
    {
        "aliases": ["激励源", "vsin", "vdc", "vpulse", "idc", "iprobe", "testbench", "测试平台", "测试台", "单测试台", "RFB", "CFB", "开闭环切换"],
        "terms": "analog testbench stimulus vsin vdc vpulse iprobe RFB CFB open-loop closed-loop feedback",
        "skills": ["analog-testbench-stimulus"],
    },
    {
        "aliases": ["连接性", "原理图检查", "schCheck", "auCdl", "悬空", "悬空节点", "端口一致", "符号引脚", "schematic connectivity", "floating pin"],
        "terms": "schematic connectivity audit schCheck symbol pin parity floating node short auCdl netlist",
        "skills": ["schematic-connectivity-audit"],
    },
    {
        "aliases": ["AMS", "Verilog-A", "Verilog-AMS", "veriloga", "vams", "行为模型", "视图绑定", "模数混合", "behavioral view", "ams_bind"],
        "terms": "ams behavioral binding verilog-a verilog-ams verilog view contract mixed-signal",
        "skills": ["ams-behavioral-binding"],
    },
    # Stage 3: maestro_measurements
    {
        "aliases": [
            "测量", "测量公式", "测量表达式", "表达式", "stb", "stb_margin", "stb-margin",
            "相位裕度", "相位余量", "增益裕度", "增益余量", "环路增益", "带宽", "摆率",
            "PSRR", "CMRR", "phaseMargin", "phase_margin", "gainMargin", "gain_margin",
            "loopGain", "loop_gain", "ugbw", "slew rate", "slew_rate", "slewrate",
        ],
        "terms": "maestro measurement formulas calculator expression dc ac stb stb_margin tran noise psrr cmrr phaseMargin gainMargin loopGain ugbw",
        "skills": ["maestro-measurement-formulas"],
    },
    {
        "aliases": ["calcVal", "跨测试", "跨测试计算", "cross-test", "cross test"],
        "terms": "maestro calcVal cross-test calculation corner alignment dependency calibration",
        "skills": ["maestro-calcval-cross-test"],
    },
    {
        "aliases": ["工作点", "直流工作点", "DCOP", "饱和区", "饱和裕量", "过驱动电压", "余量", "裕量", "vdsat", "headroom", "operating point"],
        "terms": "dcop headroom audit operating point saturation region vds vdsat overdrive branch current",
        "skills": ["dcop-headroom-audit"],
    },
    # Stage 4: simulation_debug
    {
        "aliases": ["报错", "仿真报错", "仿真失败", "eval err", "网表失败", "模型缺失", "error triage", "maestro error", "job failure"],
        "terms": "maestro error triage netlist model section corner simulator failure eval err nil",
        "skills": ["maestro-error-triage"],
    },
    {
        "aliases": ["收敛", "不收敛", "收敛失败", "不收连", "timestep", "时间步过小", "时间步长过小", "奇异矩阵", "homotopy", "convergence", "convergance", "convrgence", "timestep too small"],
        "terms": "spectre convergence debug dc homotopy singular matrix transient timestep too small gear2 trap",
        "skills": ["spectre-convergence-debug"],
    },
    {
        "aliases": ["漏电", "漏电流", "静态功耗", "功耗过高", "功耗飙升", "leakage", "quiescent", "crowbar", "subthreshold", "idd"],
        "terms": "leakage power debug quiescent current idd subthreshold gate tunneling bulk forward bias",
        "skills": ["leakage-power-debug"],
    },
    # Stage 5: pvt_mc_verification (authored in companion branch; routed natively here)
    {
        "aliases": ["PVT", "工艺角", "多工艺角", "corner", "corners", "smart prune", "ss", "ff"],
        "terms": "pvt corner closure process voltage temperature tt ss ff sf fs smart prune verification_pvt",
        "skills": ["pvt-corner-closure"],
    },
    {
        "aliases": ["蒙特卡洛", "蒙特卡罗", "MC", "失配", "良率", "随机失调", "mismatch", "monte carlo", "monte-carlo", "montecarlo", "montecalo", "pelgrom", "cpk", "yield"],
        "terms": "montecarlo mismatch yield pelgrom sigma offset cp cpk verification_mc",
        "skills": ["montecarlo-mismatch-yield"],
    },
    {
        "aliases": ["过压", "SOA", "电气断言", "电迁移", "安全工作区", "oxide stress", "electromigration", "electrical assertion"],
        "terms": "electrical assertions signoff oxide soa forward bias headroom current density electromigration",
        "skills": ["electrical-assertions-signoff"],
    },
    # Stage 6: layout_matching_vxl (authored in companion branch; routed natively here)
    {
        "aliases": ["匹配", "对称约束", "匹配约束", "WPE", "LOD", "matching", "symmetry", "orientation"],
        "terms": "analog matching constraints symmetry orientation thermal stress gradient wpe lod vxl",
        "skills": ["analog-matching-constraints"],
    },
    {
        "aliases": ["共质心", "共重心", "共质星", "Modgen", "叉指", "交指", "Dummy", "虚拟管", "common centroid", "common-centroid", "commoncentroid", "interdigitation"],
        "terms": "modgen common centroid interdigitation ABBA finger splitting perimeter dummy devices vxl",
        "skills": ["modgen-common-centroid"],
    },
    {
        "aliases": ["扩散共享", "共享扩散", "源漏拼接", "拼接", "abutment", "diffusion sharing", "chaining"],
        "terms": "diffusion abutment chaining junction sharing parasitic capacitance folding vxl",
        "skills": ["diffusion-abutment-chaining"],
    },
    {
        "aliases": ["护环", "保护环", "guardring", "guard ring", "guard-ring", "衬底隔离", "衬底环", "深N阱", "latch-up", "isolation"],
        "terms": "guardring substrate isolation nwell pplus tap deep nwell latch-up shielding vxl",
        "skills": ["guardring-substrate-isolation"],
    },
    {
        "aliases": ["飞线", "VXL", "版图连通性", "绑定检查", "flightline", "flightlines", "check_binding", "layout connectivity"],
        "terms": "vxl connectivity flightlines binder check_binding open short pin placement routing",
        "skills": ["vxl-connectivity-flightlines"],
    },
    # Stage 7: pv_pex_postsim (authored in companion branch; routed natively here)
    {
        "aliases": ["DRC", "设计规则", "RVE", "天线效应", "密度规则", "drc triage", "calibre drc"],
        "terms": "calibre drc triage spacing enclosure width via antenna density rve waiver virtuoso_pv",
        "skills": ["calibre-drc-triage"],
    },
    {
        "aliases": ["LVS", "版图对比", "网表对比", "lvs debug", "calibre lvs"],
        "terms": "calibre lvs debug pin label bulk well swap finger multiplier open short mismatch virtuoso_pv",
        "skills": ["calibre-lvs-debug"],
    },
    {
        "aliases": ["PEX", "DSPF", "寄生抽取", "寄生提取", "寄生网表", "抽取网表", "端口不匹配", "dspf integrity", "spfchecker", "port mismatch"],
        "terms": "dspf parasitic integrity pex extraction rcc rc port order units net mapping virtuoso_pv",
        "skills": ["dspf-parasitic-integrity"],
    },
    {
        "aliases": ["寄生", "后仿", "后仿真", "寄生退化", "后仿退化", "退化排查", "post-sim", "post_sim", "postlayout", "post-layout", "pre_vs_post"],
        "terms": "postlayout degradation closure pre_vs_post parasitic capacitance resistance gbw phase margin ir drop",
        "skills": ["postlayout-degradation-closure"],
    },
)


class BilingualAliases:
    def __init__(self, path: Path | None = None, *, include_native: bool = True):
        raw = None
        if path is not None:
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                raw = None
        table = json.loads(raw) if raw is not None else {"version": 2, "concepts": []}
        self.version = table.get("version", 2)
        self.sha256 = hashlib.sha256(raw).hexdigest() if raw is not None else "builtin-native-v2"
        self.by_phrase: dict[str, dict] = {}
        self.skill_terms: dict[str, list[str]] = defaultdict(list)

        concepts: list[dict] = list(_NATIVE_CONCEPTS) if include_native else []
        for concept in table.get("concepts", ()):
            concepts.append(concept)

        for idx, concept in enumerate(concepts):
            is_native = include_native and idx < len(_NATIVE_CONCEPTS)
            for phrase in concept.get("aliases", ()):
                key = unicodedata.normalize("NFKC", phrase).casefold()
                if key in self.by_phrase:
                    if is_native:
                        raise ValueError(f"Duplicate native skill routing alias: {phrase}")
                    # Native bilingual concepts take precedence over optional legacy alias entries.
                    continue
                self.by_phrase[key] = concept
            for name in concept.get("skills", ()):
                self.skill_terms[name].extend(_skill_tokens(concept.get("terms", "")))

        variants = []
        for key in sorted(self.by_phrase, key=lambda text: (-len(text), text)):
            left = r"(?<![a-z0-9_])" if key[0].isascii() and key[0].isalnum() else ""
            if key[-1].isascii() and key[-1].isalnum():
                right = r"(?![a-z0-9_])"
            elif re.match(_CJK, key[-1]):
                right = r"(?![a-z0-9_]|化)"
            else:
                right = ""
            variants.append(left + re.escape(key) + right)
        self.pattern = re.compile("|".join(variants) or r"(?!)", re.IGNORECASE | re.ASCII)

    def expand(self, text: str):
        cleaned, _ = _sanitize_query(text)
        normalized = unicodedata.normalize("NFKC", cleaned)
        terms = _skill_tokens(normalized)
        matches, additions, exclusion_groups = [], [], []
        matched_skills: set[str] = set()
        seen_matches: set[tuple[str, tuple[str, ...]]] = set()
        for match in self.pattern.finditer(normalized):
            phrase = match.group()
            folded = phrase.casefold()
            concept = self.by_phrase[folded]
            skills_list = list(concept.get("skills", ()))
            additions.extend(_skill_tokens(concept.get("terms", "")))
            additions.extend(skills_list)
            matched_skills.update(skills_list)
            dedup_key = (folded, tuple(skills_list))
            if dedup_key not in seen_matches:
                seen_matches.add(dedup_key)
                matches.append({"alias": phrase, "terms": concept.get("terms", ""), "skills": skills_list})
            if group := concept.get("exclude_skills"):
                exclusion_groups.append(group)
        original = set(terms)
        terms.extend(term for term in dict.fromkeys(additions) if term not in original)
        excluded = {name for group in exclusion_groups if matched_skills.isdisjoint(group) for name in group}
        return terms, matches, excluded


@lru_cache(maxsize=1)
def _aliases():
    return BilingualAliases(ALIAS_PATH if ALIAS_PATH.is_file() else None)


class _BM25Index:
    def __init__(self, documents, query_terms=None):
        postings = defaultdict(list)
        lengths = []
        for index, tokens in enumerate(documents):
            counts = Counter(tokens)
            lengths.append(sum(counts.values()))
            indexed_terms = counts.keys() if query_terms is None else query_terms & counts.keys()
            for term in indexed_terms:
                postings[term].append((index, counts[term]))
        self.count = len(lengths)
        total = sum(lengths)
        average = total / self.count if total else 1
        norms = [BM25_K1 * (1 - BM25_B + BM25_B * length / average) for length in lengths]
        self.weights = {}
        for term, entries in postings.items():
            df = len(entries)
            idf = math.log1p((self.count - df + 0.5) / (df + 0.5))
            self.weights[term] = [(i, idf * freq * (BM25_K1 + 1) / (freq + norms[i])) for i, freq in entries]

    def scores(self, terms):
        scores = [0.0] * self.count
        for term in dict.fromkeys(terms):
            for index, weight in self.weights.get(term, ()):
                scores[index] += weight
        return scores


def bm25_scores(query, documents):
    """One-shot BM25 for asset search. Retain postings only for the query terms."""
    terms = _skill_tokens(query)
    return _BM25Index((_skill_tokens(doc) for doc in documents), set(terms)).scores(terms)


@lru_cache(maxsize=8)
def _skill_index(documents, vocabulary):
    def tokens(name, stage, text):
        expanded, _, _ = vocabulary.expand(text)
        return [name, stage, *_skill_tokens(name), *_skill_tokens(stage), *expanded, *dict.fromkeys(vocabulary.skill_terms.get(name, ()))]
    return _BM25Index(tokens(name, stage, text) for name, stage, text in documents)


def _skill_stage(skill: dict) -> str:
    raw = skill.get("stage")
    return raw.strip() if isinstance(raw, str) and raw.strip() else "general"


def _group_catalog_by_stage(skills: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for skill in skills:
        st = _skill_stage(skill)
        grouped[st].append({
            "name": skill["name"],
            "stage": st,
            "description": skill["description"],
            "preferred": bool(skill.get("preferred", False)),
        })
    ordered_stages = sorted(grouped, key=lambda st: (_STAGE_ORDER.get(st, 999), st))
    return {
        st: sorted(grouped[st], key=lambda item: (not item["preferred"], item["name"]))
        for st in ordered_stages
    }


def _skill_sort_key(skill: dict):
    st = _skill_stage(skill)
    return (_STAGE_ORDER.get(st, 999), st, not bool(skill.get("preferred", False)), skill["name"])


def _resolve_legacy_redirect(name: str, skills: list[dict], names: set[str]):
    redir = _LEGACY_SKILL_REDIRECTS.get(name.lower())
    if not redir:
        return None
    target_name = redir["replacement_skill"]
    if target_name not in names:
        return None
    selected_skill = next(s for s in skills if s["name"] == target_name)
    candidate_row = {
        "name": selected_skill["name"],
        "stage": _skill_stage(selected_skill),
        "description": selected_skill["description"],
        "bm25": 1.0,
        "rrf": round(1 / (RRF_K + 1), 6),
    }
    return (
        target_name,
        [candidate_row],
        _group_catalog_by_stage([selected_skill]),
        {
            "requested": name.lower(),
            "replacement_skill": target_name,
            "recommended_mcp_tool": redir["recommended_mcp_tool"],
            "note": redir["note"],
        },
    )


def route(query, skills, embedding_backend=None, limit=5, *, vocabulary=None, stage=None):
    """Route a request using pure zero-vector lexical BM25 and stage catalog disclosure."""
    del embedding_backend  # Vector embeddings are permanently disabled for skill routing.
    vocabulary = vocabulary or _aliases()
    query_text, control_only = _sanitize_query(query)
    effective_limit = max(1, min(int(limit), 50)) if isinstance(limit, int) and not isinstance(limit, bool) else 5
    stage_filter = stage.strip().lower() if isinstance(stage, str) and stage.strip() else None
    terms, matches, excluded = vocabulary.expand(query_text)
    debug = {
        "alias_version": vocabulary.version,
        "alias_sha256": vocabulary.sha256,
        "matched_aliases": matches,
        "stage_filter": stage_filter,
    }
    warnings: list[str] = []

    def decision(outcome, candidates, selected=None, catalog_by_stage=None, legacy_redirect=None, resolved_from=None):
        payload = {
            "outcome": outcome,
            "selected": selected,
            "candidates": candidates,
            "catalog_by_stage": catalog_by_stage if catalog_by_stage is not None else {},
            "debug": debug,
            "scoring": "lexical",
            "warnings": warnings,
        }
        if legacy_redirect is not None:
            payload["legacy_redirect"] = legacy_redirect
        if resolved_from is not None:
            payload["resolved_from"] = resolved_from
        return payload

    if control_only and not stage_filter:
        return decision("insufficient_data", [], catalog_by_stage={})

    names = {skill["name"] for skill in skills}
    aliases: dict[str, list[str]] = {}
    for skill in skills:
        for alias in skill.get("aliases", ()):
            aliases.setdefault(alias.lower(), []).append(skill["name"])
    for match in NAMED.finditer(query_text):
        named = next((group.lower() for group in match.groups() if group), None)
        if not named:
            continue
        if named in names:
            selected_skill = next(s for s in skills if s["name"] == named)
            return decision("named_skill", [], named, _group_catalog_by_stage([selected_skill]))
        if len(aliases.get(named, [])) == 1:
            target_name = aliases[named][0]
            selected_skill = next(s for s in skills if s["name"] == target_name)
            return decision("named_skill", [], target_name, _group_catalog_by_stage([selected_skill]))
        resolved = _resolve_legacy_redirect(named, skills, names)
        if resolved is not None:
            target_name, rows, cat, redir_meta = resolved
            return decision("named_skill", rows, target_name, cat, legacy_redirect=redir_meta)
        synonym_target = resolve_native_skill_synonym(named)
        if synonym_target and synonym_target in names:
            selected_skill = next(s for s in skills if s["name"] == synonym_target)
            return decision("named_skill", [], synonym_target, _group_catalog_by_stage([selected_skill]), resolved_from=named)

    bare = query_text.casefold()
    if bare and bare not in names:
        resolved = _resolve_legacy_redirect(bare, skills, names)
        if resolved is not None:
            target_name, rows, cat, redir_meta = resolved
            return decision("named_skill", rows, target_name, cat, legacy_redirect=redir_meta)
        synonym_target = resolve_native_skill_synonym(bare)
        if synonym_target and synonym_target in names:
            selected_skill = next(s for s in skills if s["name"] == synonym_target)
            return decision("named_skill", [], synonym_target, _group_catalog_by_stage([selected_skill]), resolved_from=bare)

    pipeline_alias = None
    if stage_filter:
        pipeline_alias = _PIPELINE_STAGE_ALIASES.get(stage_filter)
        if pipeline_alias is not None:
            allowed_stages = {stage_filter} | {st.lower() for st in pipeline_alias["stages"]}
            pool = [s for s in skills if _skill_stage(s).lower() in allowed_stages]
            debug["mapped_stages"] = list(pipeline_alias["stages"])
        else:
            pool = [s for s in skills if _skill_stage(s).lower() == stage_filter]
    else:
        pool = list(skills)
    if not pool:
        return decision("insufficient_data", [], catalog_by_stage={})

    stage_pref_order = (
        {name: idx for idx, name in enumerate(pipeline_alias["preferred_skills"])}
        if pipeline_alias is not None
        else {}
    )

    def _pool_sort_key(skill: dict):
        if stage_pref_order:
            return (stage_pref_order.get(skill["name"], 999), *_skill_sort_key(skill))
        return _skill_sort_key(skill)

    is_broad = (not control_only) and (query_text.casefold() in _BROAD_QUERIES)
    if is_broad:
        ordered = sorted(pool, key=_pool_sort_key)
        rows = [
            {
                "name": s["name"],
                "stage": _skill_stage(s),
                "description": s["description"],
                "bm25": 0.0,
                "rrf": round(1 / (RRF_K + idx + 1), 6),
            }
            for idx, s in enumerate(ordered[:effective_limit])
        ]
        return decision("matched", rows, catalog_by_stage=_group_catalog_by_stage(ordered))

    documents = tuple(
        (
            s["name"],
            _skill_stage(s),
            " ".join([s["description"], *s.get("examples", ()), *s.get("aliases", ())]),
        )
        for s in pool
    )
    lexical = _skill_index(documents, vocabulary).scores(terms)
    direct_skills = {name for m in matches for name in m["skills"]}
    rows = []
    for skill, score in zip(pool, lexical):
        boosted = score + (BASE_BOOST if score > 0 and skill.get("preferred") else 0.0)
        if skill["name"] in direct_skills:
            boosted += 1.0
        if stage_pref_order and skill["name"] in stage_pref_order and boosted > 0:
            boosted += 0.25 / (stage_pref_order[skill["name"]] + 1)
        rows.append({
            "name": skill["name"],
            "stage": _skill_stage(skill),
            "description": skill["description"],
            "bm25": round(boosted, 4),
            "rrf": 0.0,
        })
    for rank, index in enumerate(
        sorted(
            (i for i, row in enumerate(rows) if row["bm25"] > 0 and row["name"] not in excluded),
            key=lambda i: (-rows[i]["bm25"], rows[i]["name"]),
        )
    ):
        rows[index]["rrf"] = round(1 / (RRF_K + rank + 1), 6)

    rows = [row for row in rows if row["name"] not in excluded]
    ranked = sorted(rows, key=lambda row: (-row["rrf"], -row["bm25"], row["name"]))
    shortlist = [row for row in ranked if row["bm25"] > 0][:effective_limit]

    if stage_filter:
        if not shortlist:
            ordered = sorted(pool, key=_pool_sort_key)
            shortlist = [
                {
                    "name": s["name"],
                    "stage": _skill_stage(s),
                    "description": s["description"],
                    "bm25": 0.0,
                    "rrf": round(1 / (RRF_K + idx + 1), 6),
                }
                for idx, s in enumerate(ordered[:effective_limit])
            ]
        return decision("matched", shortlist, catalog_by_stage=_group_catalog_by_stage(pool))

    if shortlist:
        by_name = {s["name"]: s for s in pool}
        matched_specs = [by_name[row["name"]] for row in shortlist if row["name"] in by_name]
        return decision("matched", shortlist, catalog_by_stage=_group_catalog_by_stage(matched_specs))
    return decision("insufficient_data", [], catalog_by_stage={})


GUIDANCE = {
    "named_skill": "The user named this skill; load it with skill_read.",
    "fast_path": "One skill is a clear match; load it with skill_read.",
    "matched": "Matched skills and stage catalog returned; load the chosen skill with skill_read.",
    "stage2_needed": "Several skills are plausible; choose from the candidates by their descriptions, or none.",
    "insufficient_data": "No skill matched this query; browse all stages with skill_search(query='all') or read analog-copilot://skills/catalog.",
}


def route_preferring(query, skills, imported, embedding_backend=None, limit=5, *, vocabulary=None, stage=None):
    """Route skills, honoring explicit names, stage filters, and optional imported overlays."""
    del embedding_backend
    query_text, control_only = _sanitize_query(query)
    if control_only and not stage:
        return route(query, skills, limit=limit, vocabulary=vocabulary, stage=stage)
    if NAMED.search(query_text) or query_text.casefold() in _LEGACY_SKILL_REDIRECTS or query_text.casefold() in _NATIVE_SKILL_SYNONYMS:
        decision = route(query_text, skills, limit=limit, vocabulary=vocabulary, stage=stage)
        if decision["outcome"] == "named_skill":
            return decision
    if stage or query_text.casefold() in _BROAD_QUERIES or not imported:
        return route(query_text, skills, limit=limit, vocabulary=vocabulary, stage=stage)
    vocabulary = vocabulary or _aliases()
    _, matches, _ = vocabulary.expand(query_text)
    direct = {name for match in matches for name in match["skills"]}
    preferred_names = set(imported).union(direct)
    preferred = [skill for skill in skills if skill["name"] in preferred_names]
    if preferred and len(preferred) < len(skills):
        first = route(query_text, preferred, limit=limit, vocabulary=vocabulary, stage=stage)
        if first["outcome"] != "insufficient_data":
            return first
    return route(query_text, skills, limit=limit, vocabulary=vocabulary, stage=stage)


def _catalog_stamp(roots):
    """Detect edits (including restored mtimes), additions, removals and directory replacements."""
    version = []
    for root in roots:
        if not Path(root).exists():
            continue
        for directory, folders, files in os.walk(root):
            folders[:] = sorted(f for f in folders if not f.startswith(".") and f not in ("node_modules", "__pycache__"))
            version.append((directory, os.lstat(directory).st_ctime_ns))
            if "SKILL.md" in files:
                stat = os.lstat(os.path.join(directory, "SKILL.md"))
                version.append((stat.st_ino, stat.st_ctime_ns, stat.st_size))
    return version


def build_tools(settings, registry=None, embedding_backend=None, store=None):
    del embedding_backend
    if registry is None:
        roots = default_skill_roots(settings.root)
        registry = SkillRegistry(
            roots,
            allow_override=True,
            roots_provider=lambda: default_skill_roots(settings.root),
        )
    elif (
        settings is not None
        and getattr(registry, "_roots_provider", None) is None
        and not registry.allow_override
        and tuple(registry.roots) == ((Path(settings.root).expanduser().resolve() / "skills").resolve(),)
    ):
        registry.enable_dynamic_overrides(settings.root)
    alias_path = settings.root / "configs/skills/bilingual_skill_aliases.json"
    vocabulary = BilingualAliases(alias_path if alias_path.is_file() else (ALIAS_PATH if ALIAS_PATH.is_file() else None))
    lock = Lock()

    def search(args, context):
        with lock:
            snapshot = registry.refresh_if_changed()
            if store is not None:
                store.refresh()
            imported = set(store.skills) if store is not None else set()
        query = args.get("query", "")
        stage = args.get("stage")
        limit = args.get("limit", 5)
        decision = route_preferring(query, snapshot["skills"], imported, limit=limit, vocabulary=vocabulary, stage=stage)
        decision["debug"]["catalog_generation"] = snapshot["generation"]
        for row in decision["candidates"]:
            row["source"] = "cadence" if row["name"] in imported else "project"
        if "legacy_redirect" in decision:
            redir = decision["legacy_redirect"]
            decision["guidance"] = (
                f"Legacy skill '{redir['requested']}' was retired; load native skill "
                f"'{redir['replacement_skill']}' with skill_read (recommended MCP tool: {redir['recommended_mcp_tool']})."
            )
        else:
            decision["guidance"] = GUIDANCE[decision["outcome"]]
        return Observation(
            summary=f"Skill routing: {decision['outcome']}" + (f" -> {decision['selected']}" if decision["selected"] else ""),
            data=decision,
            evidence_level="administrative",
        )

    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "query": {"type": "string", "minLength": 0, "maxLength": 2000},
            "stage": {"type": "string", "minLength": 1, "maxLength": 64},
            "limit": {"type": "integer", "minimum": 1, "maximum": 25},
        },
    }
    return [ToolDefinition(
        "skill_search",
        "Route a Chinese, English, or mixed analog IC request to native skills using zero-vector lexical BM25 and stage filtering. "
        "Pass stage='<stage_id>' or an empty/broad query ('', 'all', 'catalog') to browse the stage-grouped skill catalog. "
        "Load the chosen skill with skill_read.",
        schema,
        search,
        timeout_seconds=60,
        public=True,
    )]
