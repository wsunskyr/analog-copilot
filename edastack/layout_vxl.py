"""Layout write, shortcut, schematic and Layout XL operations.

The compatibility facade keeps the historical ``virtuoso_vxl_pv`` import path.
This module owns the saved-view and Layout XL boundary.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, deque
from datetime import datetime, timezone
from decimal import DecimalException
from fnmatch import fnmatchcase
import hashlib
from heapq import heapify, heappop, heappush
import inspect
from itertools import islice
import json
import os
import posixpath
import re
import shlex
import math
import time
from pathlib import Path
import subprocess
from typing import Any
import uuid

from . import analog_layout_planner as analog
from .pdk_config import block_drc_waivers
from .pdk_registry import PV_MODES, PdkConfigView, config_digest, get_pdk_config, load_pdk_registry, pdk_config_dir
from .pdk_profile import load_pdk_profile, load_pdk_profiles
from .settings import configured_readonly_prefixes
from .spectre_guard import logical_netlist_lines, netlist_number

READONLY_PREFIXES = configured_readonly_prefixes()
_CELL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,200}")
_PARAM_TOKEN = re.compile(r"[A-Za-z0-9_.:+-]{1,120}")
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_HI_DIALOG_CALL = re.compile(
    r"\b([a-z]{1,4}Hi[A-Z][A-Za-z0-9_]*|hiDisplay[A-Za-z0-9_]*|hiShow[A-Za-z0-9_]*Form)\s*\("
)

_PDK_PROFILES = load_pdk_profiles()


def _profile_for_request(request=None, *, technology=None):
    request = request or {}
    pdk = request.get("pdk") if isinstance(request, dict) else None
    if pdk:
        try:
            return load_pdk_profile(pdk)
        except (FileNotFoundError, TypeError, ValueError):
            pass
    for profile in _PDK_PROFILES.values():
        if technology and profile.oa_library == technology:
            return profile
    return None


def _profile_has_mim(profile):
    roles = profile.get("device_targets", {}).get("roles", {}) if profile else {}
    return isinstance(roles.get("mim"), dict) and bool(roles["mim"].get("master"))


def _profile_routing_layers(profile):
    if not profile:
        return tuple(f"M{number}" for number in range(1, 10))
    layers = profile.get("routing_layers", {})
    return tuple(name.split("/", 1)[0] for name in layers
                 if isinstance(name, str) and name.endswith("/drawing"))


def _profile_pin_layers(profile):
    strategy = profile.pin_strategy if profile else {}
    return tuple(strategy.get("layers", {}).keys()) + tuple(strategy.get("topmetal", {}).keys())


def _craft_graph_gate(request, layout_var, schematic_var):
    profile = _profile_for_request(request)
    condition = f"techGetTechLibName(ddGetObj({layout_var}~>libName))=={q(profile.oa_library)} && " if profile else ""
    return f"when({condition}esCraftGraphFits({schematic_var})"

def q(text: str) -> str:
    """SKILL string literal quoting with pure-ASCII octal escaping for control/non-ASCII bytes."""
    out = ['"']
    for b in text.encode("utf-8"):
        ch = chr(b)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif 32 <= b <= 126:
            out.append(ch)
        else:
            out.append(f"\\{b:03o}")
    out.append('"')
    return "".join(out)


class _SkillRecordError(RuntimeError):
    def __init__(self, name: str, execution_status: str, result: dict):
        self.execution_status = execution_status
        self.result = result
        self.errors = list(map(str, result.get("errors") or [result.get("output") or "no SKILL record"]))
        super().__init__(f"{name}: " + "; ".join(self.errors)[:500])


def _skill_record(client, skill: str, remaining, directory, name: str):
    from . import virtuoso_adapter as va

    timeout = min(120, remaining())
    try:
        found = client.execute_skill(skill, timeout=timeout, retry_connect=False).model_dump(mode="json")
    except (OSError, subprocess.TimeoutExpired) as exc:
        found = {"status": "error", "errors": [str(exc)], "metadata": {"outcome": "unknown"}}
    va._write(directory / f"{name}.json", found)
    status = va.classify_bridge(found)
    if status != "succeeded":
        raise _SkillRecordError(name, status, found)
    output = (found.get("output") or "").strip()
    return [] if output == "nil" else va._parse_output(output)


def _validate_remote_path(path: Any, what: str, *, allow_readonly: bool = False) -> str:
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 1024 or "\x00" in path or "\n" in path or "\r" in path:
        raise ValueError(f"{what} must be a single-line absolute POSIX path")
    parts = [p for p in path.split("/") if p]
    if ".." in parts:
        raise ValueError(f"{what} must not contain '..' path traversal")
    norm = posixpath.normpath("/" + path.lstrip("/"))
    if not allow_readonly:
        for prefix in READONLY_PREFIXES:
            if norm == prefix or norm.startswith(prefix + "/"):
                raise ValueError(f"{what} refuses read-only path under {prefix}")
    return norm

def validate_write_file(args: dict[str, Any]) -> dict[str, Any]:
    path = _validate_remote_path(args.get("filePath"), "filePath", allow_readonly=False)
    content = args.get("content")
    if not isinstance(content, str) or "\x00" in content:
        raise ValueError("content must be a string without NUL bytes")
    if len(content.encode("utf-8")) > 256_000:
        raise ValueError("content must be at most 256000 bytes")
    append = args.get("append", False)
    create_parents = args.get("createParents", True)
    if not isinstance(append, bool) or not isinstance(create_parents, bool):
        raise ValueError("append and createParents must be booleans")
    return {
        "filePath": path,
        "content": content,
        "append": append,
        "createParents": create_parents,
    }


def write_file_skill(request: dict[str, Any]) -> str:
    """Standalone SKILL to write or append a remote text file without depending on virtuoso_context."""
    path = request["filePath"]
    content = request["content"]
    mode = "a" if request["append"] else "w"
    parent = posixpath.dirname(path)
    chunks = [content[i : i + 512] for i in range(0, len(content), 512)] or [""]
    writes = " ".join(f'fprintf(esP "%s" {q(chunk)})' for chunk in chunks)
    mkdir = (
        f'unless(isDir({q(parent)}) errset(createDirHier({q(parent)}))) '
        if request.get("createParents", True) and parent and parent != "/"
        else ""
    )
    byte_len = len(content.encode("utf-8"))
    return (
        "let((esP) "
        + mkdir
        + f'esP=outfile({q(path)} {q(mode)}) '
        + f'unless(esP error("cannot open file for writing: %s" {q(path)})) '
        + writes
        + " close(esP) "
        + f'list("ok" {q(path)} {byte_len} {q(mode)}))'
    )


def perform_write_file(client, request: dict[str, Any], directory, remaining) -> dict[str, Any]:
    skill = write_file_skill(request)
    (directory / "submitted.il").write_text(skill, encoding="ascii")
    record = _skill_record(client, skill, remaining, directory, "write_file")
    if len(record) >= 4 and record[0] == "ok":
        return {
            "execution_status": "succeeded",
            "summary": f"Wrote {record[2]} bytes to {record[1]} (mode {record[3]}).",
            "data": {"path": record[1], "bytes": int(record[2]), "mode": record[3]},
        }
    return {
        "execution_status": "failed",
        "summary": f"Failed to write {request['filePath']}: unexpected SKILL output {record!r}",
        "data": {"raw": record},
    }


# ------------------------------------------------------------------ 2. execute_shortcut


def _in_double_quotes(text: str, pos: int) -> bool:
    in_q = False
    escaped = False
    for ch in text[:pos]:
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
        elif ch == '"':
            in_q = not in_q
    return in_q


def resolve_shortcut(template: str, params: dict[str, Any] | None = None) -> str:
    """Safely substitute {param} placeholders in a SKILL shortcut template."""
    if not isinstance(template, str) or not template.strip() or len(template) > 20_000:
        raise ValueError("shortcut template/command must be a non-empty string up to 20000 chars")
    if not template.isascii() or "\x00" in template:
        raise ValueError("shortcut template/command must be ASCII without NUL")
    params = params or {}
    if not isinstance(params, dict):
        raise ValueError("params must be an object mapping parameter names to values")

    def _sub(match: re.Match) -> str:
        key = match.group(1)
        if key not in params:
            raise ValueError(f"missing shortcut parameter: {key}")
        val = params[key]
        if isinstance(val, bool):
            text = "t" if val else "nil"
        elif isinstance(val, (int, float)):
            text = str(val)
        elif isinstance(val, str):
            text = val
        else:
            raise ValueError(f"shortcut parameter {key}: unsupported type {type(val).__name__}")
        if "\x00" in text or "\n" in text or "\r" in text or not text.isascii():
            raise ValueError(f"shortcut parameter {key}: must be single-line ASCII")
        if _in_double_quotes(template, match.start()):
            return text.replace("\\", "\\\\").replace('"', '\\"')
        if not _PARAM_TOKEN.fullmatch(text):
            raise ValueError(
                f"shortcut parameter {key}: unquoted value {text!r} contains disallowed characters"
            )
        return text

    return _PLACEHOLDER.sub(_sub, template)


def check_shortcut_safety(code: str) -> str | None:
    """Block interactive calls and *Hi* dialog/interactive functions."""
    from . import virtuoso_adapter as va

    reason = va.interactive_call(code)
    if reason:
        return reason
    hi_match = _HI_DIALOG_CALL.search(code)
    if hi_match:
        return f"{hi_match.group(1)}() opens an interactive dialog/prompt; use non-interactive SKILL instead."
    return None


def validate_shortcut(args: dict[str, Any]) -> dict[str, Any]:
    template = args.get("template") if "template" in args else args.get("command")
    params = args.get("params") or {}
    resolved = resolve_shortcut(template, params)
    reason = check_shortcut_safety(resolved)
    if reason:
        raise ValueError(f"Not sent: {reason}")
    pid = args.get("expected_virtuoso_pid")
    if pid is not None and (type(pid) is not int or pid <= 0):
        raise ValueError("expected_virtuoso_pid must be positive")
    return {
        "template": template,
        "params": params,
        "resolved_code": resolved,
        **({"expected_virtuoso_pid": pid} if pid is not None else {}),
    }


def perform_shortcut(client, request: dict[str, Any], directory, remaining, endpoint: dict) -> dict[str, Any]:
    from . import virtuoso_adapter as va

    code = request["resolved_code"]
    guard = client.dialogs.enable_guard(
        pid=request.get("expected_virtuoso_pid"),
        timeout=min(15, remaining()),
        protect_inflight=True,
        local_gui=endpoint.get("mode") == "local",
    )
    if hasattr(guard, "model_dump"):
        va._write(directory / "guard_inspection.json", guard.model_dump(mode="json"))
    relaxed = request.get("dialog_guard") == "relaxed" and getattr(guard, "status", None) == "indeterminate"
    skill = va.session_skill(code)
    skill = va.saved_views_first(code, skill)
    skill = va.unsaved_windows_kept(code, skill)
    (directory / "submitted.il").write_text(skill, encoding="ascii")
    va._write(directory / "progress.json", {"phase": "request_sending", "operation": "shortcut"})
    if relaxed:
        result = va._recoverable_unguarded(client, skill, remaining())
    else:
        result = client.execute_skill(skill, timeout=remaining(), retry_connect=False)
    raw = result.model_dump(mode="json")
    if relaxed:
        raw.setdefault("metadata", {})["dialog_guard_relaxed"] = guard.model_dump(mode="json")
    va._write(directory / "bridge_result.json", raw)
    execution = va.classify_bridge(raw)
    data: dict[str, Any] = {"endpoint": endpoint, "bridge_result": raw, "resolved_code": code}
    if execution == "succeeded":
        record = va._parse_output(raw.get("output", ""))
        if len(record) == 2 and record[0] == "precondition_failed":
            execution = "not_run"
            data["precondition"] = {"passed": False, "reason": record[1]}
        elif len(record) == 2 and record[0] == "executed":
            data.update(precondition={"passed": True}, return_value=record[1])
        else:
            execution = "unknown"
    hint = va.skill_hint(raw.get("errors", [])) if execution == "failed" else None
    if hint:
        data["hint"] = hint
    return {
        "execution_status": execution,
        "summary": f"Virtuoso shortcut: {execution}" + (f". Hint: {hint}" if hint else ""),
        "data": data,
        "errors": raw.get("errors", []),
    }


# ------------------------------------------------------------------ 3. schematic_patch


def validate_schematic_patch(args: dict[str, Any]) -> dict[str, Any]:
    from . import schematic_draw as sd

    lib = args.get("lib")
    cell = args.get("cell")
    view = args.get("view", "schematic")
    updates = args.get("updates")
    normalized = sd.validate_patch(lib, cell, updates, view=view)
    return {"lib": lib, "cell": cell, "view": view, "updates": normalized}


def perform_schematic_patch(client, request: dict[str, Any], directory, remaining) -> dict[str, Any]:
    from . import schematic_draw as sd

    lib, cell, view = request["lib"], request["cell"], request["view"]
    skill = sd.patch_params_skill(lib, cell, request["updates"], view=view)
    (directory / "submitted.il").write_text(skill, encoding="ascii")
    record = _skill_record(client, skill, remaining, directory, "schematic_patch")
    errors = int(record[0]) if len(record) > 0 and record[0] is not None else -1
    warnings = int(record[1]) if len(record) > 1 and record[1] is not None else 0
    saved = record[2] is True if len(record) > 2 else False
    inst_records = record[3] if len(record) > 3 and isinstance(record[3], list) else []
    instances = {}
    missing = []
    for entry in inst_records:
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        iname, istatus = entry[0], entry[1]
        props = {}
        if len(entry) > 2 and isinstance(entry[2], list):
            for kv in entry[2]:
                if isinstance(kv, list) and len(kv) == 2:
                    val = str(kv[1])
                    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                        val = val[1:-1]
                    props[str(kv[0])] = val
        instances[iname] = {"status": istatus, "params": props}
        if istatus != "ok":
            missing.append(iname)
    ok = saved and errors == 0 and not missing
    return {
        "execution_status": "succeeded" if ok else "failed",
        "summary": (
            f"Patched {len(instances)} instance(s) in {lib}/{cell}/{view}: "
            f"schCheck {errors} errors {warnings} warnings, saved={saved}"
            + (f"; missing instances: {missing}" if missing else "")
        ),
        "data": {
            "lib": lib,
            "cell": cell,
            "view": view,
            "check_errors": errors,
            "check_warnings": warnings,
            "saved": saved,
            "instances": instances,
            "missing_instances": missing,
        },
    }


# ------------------------------------------------------------------ 4. virtuoso_vxl


VXL_ACTIONS = ("promote_pulsic", "gen_from_source", "check_binding", "place_pins", "route", "export_gds")
# Compact source-generated rows for profiles with a native MIM device can
# leave no legal differential-pair corridor at a sub-grid channel.  Keep the
# historical 1.5 um floor for that capability only.
MIN_MIM_ROUTABLE_CHANNEL_UM = 1.5


def _validate_pin_spec(pin: Any, default_layer: str | None) -> dict[str, Any]:
    if not isinstance(pin, dict) or not isinstance(pin.get("name"), str) or not pin["name"].strip():
        raise ValueError("each pin must have a non-empty name")
    name = pin["name"].strip()
    if len(name) > 80 or not name.isascii() or not name.isprintable():
        raise ValueError(f"pin name {name!r} contains invalid characters")
    layer = pin.get("layer", default_layer)
    if layer is not None and (not isinstance(layer, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:/[A-Za-z][A-Za-z0-9_]*)?", layer)):
        raise ValueError(f"pin {name}: invalid layer {layer!r}")
    for coord in ("x", "y"):
        v = pin.get(coord)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not -1e6 <= v <= 1e6:
            raise ValueError(f"pin {name}: finite layout coordinate {coord} is required")
    w = pin.get("width", 0.2)
    h = pin.get("height", 0.2)
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 50 for v in (w, h)):
        raise ValueError(f"pin {name}: width and height must be positive numbers <= 50")
    direction = pin.get("direction")
    if "direction" in pin and direction not in ("input", "output", "inputOutput"):
        raise ValueError(f"pin {name}: direction must be input, output or inputOutput")
    return {
        "name": name,
        "layer": layer,
        "x": float(pin["x"]),
        "y": float(pin["y"]),
        "width": float(w),
        "height": float(h),
        "direction": direction,
    }


def validate_vxl(args: dict[str, Any]) -> dict[str, Any]:
    action = args.get("action")
    if action not in VXL_ACTIONS:
        raise ValueError("vxl action must be one of " + ", ".join(VXL_ACTIONS))
    for key in ("lib", "cell"):
        if not isinstance(args.get(key), str) or not _CELL_NAME.fullmatch(args[key]):
            raise ValueError(f"{key} must be a valid library or cell name")
    layout_view = args.get("layout_view", "layout")
    sch_view = args.get("sch_view", "schematic")
    source_view = args.get("source_view", "layout_pulsic")
    for key, val in (("layout_view", layout_view), ("sch_view", sch_view), ("source_view", source_view)):
        if not isinstance(val, str) or not _CELL_NAME.fullmatch(val):
            raise ValueError(f"{key} must be a valid view name")
    replace = args.get("replace", False)
    if not isinstance(replace, bool):
        raise ValueError("replace must be a boolean")
    pin_layer = args.get("pin_layer")
    if "pin_layer" in args and (not isinstance(pin_layer, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:/[A-Za-z][A-Za-z0-9_]*)?", pin_layer)):
        raise ValueError("pin_layer must be a valid metal layer name such as M1")
    pin_size = args.get("pin_size", 0.2)
    if isinstance(pin_size, bool) or not isinstance(pin_size, (int, float)) or not 0 < pin_size <= 50:
        raise ValueError("pin_size must be a positive number <= 50")

    pins = None
    if "pins" in args and args["pins"] is not None:
        if not isinstance(args["pins"], list) or len(args["pins"]) > 256:
            raise ValueError("pins must be a list of at most 256 pin specifications")
        pins = [_validate_pin_spec(p, pin_layer) for p in args["pins"]]
        if len({p["name"] for p in pins}) != len(pins):
            raise ValueError("pin names must be unique")
    pdk = args.get("pdk")
    if "pdk" in args:
        get_pdk_config(pdk)
    nets = args.get("nets")
    if "nets" in args and (action != "route" or not isinstance(nets, list) or not 1 <= len(nets) <= 128 or
                           any(not isinstance(net, str) or not 1 <= len(net) <= 160 or not net.isascii()
                               or not net.isprintable() or net != net.strip() for net in nets)
                           or len(set(nets)) != len(nets)):
        raise ValueError("route nets must be 1 to 128 unique exact net names")
    if action in {"place_pins", "route", "gen_from_source", "promote_pulsic"} and layout_view == sch_view:
        raise ValueError("the editable layout_view must differ from sch_view")
    if action == "promote_pulsic" and layout_view == source_view:
        raise ValueError("promote_pulsic needs a separate target layout_view")
    channel = args.get("channel_spacing_um", 1.5)
    if (isinstance(channel, bool) or not isinstance(channel, (int, float)) or not 0 <= channel <= 50
            or "channel_spacing_um" in args and action != "gen_from_source"):
        raise ValueError("channel_spacing_um must be between 0 and 50 for gen_from_source")

    return {
        "action": action,
        "lib": args["lib"],
        "cell": args["cell"],
        "layout_view": layout_view,
        "sch_view": sch_view,
        "source_view": source_view,
        "replace": replace,
        "pin_layer": pin_layer,
        "pin_size": float(pin_size),
        "pins": pins,
        "pdk": pdk,
        "nets": nets,
        "channel_spacing_um": float(channel),
    }


def _effective_channel_spacing(request):
    channel = request["channel_spacing_um"]
    profile = _profile_for_request(request)
    if _profile_has_mim(profile) and 0 < channel < MIN_MIM_ROUTABLE_CHANNEL_UM:
        return MIN_MIM_ROUTABLE_CHANNEL_UM
    return channel



_INSTANCE_SKILL = r"""
procedure(esVxlRealInst(inst)
  inst~>purpose!="pin" && inst~>cellName!="noConn" &&
    !(inst~>libName=="basic" && member(inst~>cellName list("ipin" "opin" "iopin")))
)
procedure(esVxlBaseSuffix(suffix)
  pcreMatchp("^([.][0-9]+|[(][0-9]+[)]|<[0-9]+>|\\[[0-9]+\\])+$" suffix)
)
procedure(esVxlSourceName(name sourceNames)
  let((plain best)
    plain=if(substring(name 1 1)=="|" then substring(name 2) else name)
    best=or(car(member(name sourceNames)) car(member(plain sourceNames)))
    unless(best
      foreach(source sourceNames
        when(strlen(plain)>strlen(source) && (!best || strlen(source)>strlen(best)) &&
             substring(plain 1 strlen(source))==source &&
             esVxlBaseSuffix(substring(plain strlen(source)+1))
          best=source)))
    best
  )
)
procedure(esVxlInstanceMap(cv sch)
  let((names table source)
    names=mapcar(lambda((i) i~>name) setof(i sch~>instances esVxlRealInst(i)))
    table=makeTable('esVxlSourceMap nil)
    foreach(inst cv~>instances
      when(esVxlRealInst(inst)
        source=or(esVxlSourceName(inst~>name names) "")
        table[source]=cons(inst table[source])))
    list(names table)
  )
)
procedure(esVxlFirstProp(inst names)
  let((value prop)
    foreach(name names
      when(!value && (prop=dbGetPropByName(inst name)) value=prop~>value))
    value
  )
)
procedure(esVxlInstanceRow(inst)
  list(inst~>name inst~>libName inst~>cellName
       esVxlFirstProp(inst list("fingers" "Fingers" "nf" "nr"))
       esVxlFirstProp(inst list("simM" "m" "mr" "MR" "multi" "Multiplier"))
       when(esCraftFirstNum(inst list("w" "Wfg" "Total Width (M)" "wr")) &&
            esCraftFirstNum(inst list("l" "Length (M)" "lr"))
         list(esCraftFirstNum(inst list("w" "Wfg" "Total Width (M)" "wr"))
              esCraftFirstNum(inst list("l" "Length (M)" "lr"))))
       when(esCraftMim(inst)
         list(esCraftFirstNum(inst list("lt" "l" "Length (M)"))
              esCraftFirstNum(inst list("wt" "w" "Total Width (M)"))
              esCraftFirstNum(inst list("total_m" "m" "mr" "MR" "Multiplier")))))
)
procedure(esVxlInventory(cv sch)
  let((mapping names table rows)
    mapping=esVxlInstanceMap(cv sch)
    names=car(mapping)
    table=cadr(mapping)
    rows=mapcar(lambda((name)
      list(name mapcar(lambda((i) i~>name) table[name]))) names)
    list(mapcar('esVxlInstanceRow setof(i sch~>instances esVxlRealInst(i)))
         mapcar('esVxlInstanceRow setof(i cv~>instances esVxlRealInst(i)))
         rows when(cv~>mosaics t))
  )
)
procedure(esVxlNetBinding(cv sch)
  let((mapping table missing term)
    mapping=esVxlInstanceMap(cv sch)
    table=cadr(mapping)
    foreach(st sch~>terminals
      term=dbFindTermByName(cv st~>name)
      unless(term && st~>net && term~>net~>name==st~>net~>name
        missing=cons(list("top" st~>name) missing)))
    foreach(n sch~>nets
      foreach(it n~>instTerms
        when(esVxlRealInst(it~>inst)
          foreach(inst table[it~>inst~>name]
            unless(exists(lt inst~>instTerms lt~>name==it~>name && lt~>net~>name==n~>name)
              missing=cons(list(inst~>name it~>name n~>name) missing))))))
    reverse(missing)
  )
)
procedure(esVxlLegacyChannelPlace(cv sch channel)
  let((mapping table devices row gap y x top origin delta box grid kind term rows)
    when(cv~>mosaics error("Channel placement cannot move an OA mosaic"))
    mapping=esVxlInstanceMap(cv sch)
    table=cadr(mapping)
    rows=makeTable('esVxlChannelRows nil)
    foreach(name sort(car(mapping) 'alphalessp)
      devices=sort(append(table[name] nil) lambda((a b) alphalessp(a~>name b~>name)))
      unless(devices error("Missing layout instance for %s" name))
      foreach(inst devices
        term=lowerCase(inst~>cellName)
        kind=cond((pcreMatchp("^(pch|pmos|pfet)" term) "p")
                  (pcreMatchp("^(nch|nmos|nfet)" term) "n")
                  (t "passive"))
        rows[kind]=cons(inst rows[kind])))
    when(table[""] error("Unmapped layout instances in channel placement"))
    grid=techGetMfgGridResolution(techGetTechFile(cv))
    unless(numberp(grid) && grid>0 error("Placement requires a manufacturing grid"))
    gap=esVxlGridCeil(channel grid)
    y=gap
    foreach(kind list("n" "p" "passive")
      row=reverse(rows[kind])
      x=gap
      top=y
      foreach(inst row
        box=inst~>bBox
        unless(box error("No placement bounds for %s" inst~>name))
        origin=inst~>xy
        delta=list((x+esVxlGridCeil(xCoord(origin)-xCoord(car(box)) grid))*grid-xCoord(origin)
                   (y+esVxlGridCeil(yCoord(origin)-yCoord(car(box)) grid))*grid-yCoord(origin))
        unless(dbMoveFig(inst nil list(delta "R0" 1.0)) && esVxlOnGrid(inst~>xy grid)
          error("Channel placement failed for %s" inst~>name))
        box=inst~>bBox
        top=max(top esVxlGridCeil(yCoord(cadr(box)) grid))
        x=esVxlGridCeil(xCoord(cadr(box)) grid)+gap
      )
      when(row y=top+gap)
    )
    t
  )
)
"""


# Read only bounded, literal PDK CDF values. Each new receipt is optional for older bridge clients.
_CRAFT_READ_SKILL = r"""
procedure(esCraftParam(inst key)
  let((cdf p)
    cdf=cdfGetInstCDF(inst)
    p=when(cdf cdfFindParamByName(cdf key))
    when(p p~>value)))
procedure(esCraftNum(inst key)
  let((v)
    v=esCraftParam(inst key)
    if(numberp(v) then v else when(stringp(v) car(errset(cdfParseFloatString(v) nil))))))
procedure(esCraftFirstParam(inst keys)
  let((value)
    foreach(key keys when(value==nil value=esCraftParam(inst key)))
    value))
procedure(esCraftFirstNum(inst keys)
  let((value)
    value=esCraftFirstParam(inst keys)
    if(numberp(value) then value else when(stringp(value) car(errset(cdfParseFloatString(value) nil))))))
procedure(esCraftBaseLayer(inst)
  let((layer)
    foreach(it inst~>instTerms
      foreach(pin it~>term~>pins
        foreach(fig pin~>figs when(!layer && fig~>layerName layer=fig~>layerName))))
    layer))
procedure(esCraftMim(inst)
  and(esCraftFirstNum(inst list("lt" "l" "Length (M)"))
      esCraftFirstNum(inst list("wt" "w" "Total Width (M)"))
      esCraftFirstParam(inst list("aryX" "ary_x"))))
procedure(esCraftGraphFits(sch)
  length(sch~>instances)<=256)
procedure(esCraftGraph(sch)
  let((rows)
    unless(esCraftGraphFits(sch) error("Analog placement inventory exceeds budget"))
    foreach(i sch~>instances when(esVxlRealInst(i)
      rows=cons(list(i~>name i~>libName i~>cellName
        foreach(mapcar it i~>instTerms list(it~>name it~>net~>name))
        foreach(mapcar k list("w" "Wfg" "Total Width (M)" "wf" "l" "Length (M)" "fingers" "Fingers"
                              "simM" "m" "mr" "MR" "Multiplier" "multi" "lt" "wt" "aryX" "aryY" "total_c" "mimflag")
          list(k esCraftParam(i k)))) rows)))
    rows))
procedure(esCraftPlates(i)
  setof(f i~>master~>shapes f~>objType=="rect" && cadr(f~>lpp)=="drawing" &&
        pcreMatchp("(?i)(CTM|MIM|CAP)" car(f~>lpp))))
procedure(esCraftEdges(i)
  let((low high left right box x)
    foreach(it i~>instTerms when(member(lowerCase(it~>name) list("s" "d" "source" "drain"))
      foreach(pin it~>term~>pins foreach(fig pin~>figs
        when(fig~>bBox && fig~>layerName==esCraftBaseLayer(i)
          box=dbTransformBBox(fig~>bBox i~>transform)
          x=xCoord(centerBox(box))
          when(!low || x<low low=x left=it~>net~>name)
          when(!high || x>high high=x right=it~>net~>name))))))
    list(left right)))
procedure(esCraftTerminalOver(i net od)
  exists(it i~>instTerms it~>net~>name==net && member(lowerCase(it~>name) list("s" "d" "source" "drain")) &&
    exists(pin it~>term~>pins exists(fig pin~>figs fig~>layerName==esCraftBaseLayer(i) &&
      let((metal)
        metal=dbTransformBBox(fig~>bBox i~>transform)
        min(xCoord(cadr(metal)) xCoord(cadr(od)))>max(xCoord(car(metal)) xCoord(car(od))) &&
        min(yCoord(cadr(metal)) yCoord(cadr(od)))>max(yCoord(car(metal)) yCoord(car(od))))))))
procedure(esCraftAbutClear(a b net)
  let((wA wB minW bad ta tb pa pb fa fb ba bb isGateA isGateB)
    wA=xCoord(cadr(a~>bBox))-xCoord(car(a~>bBox))
    wB=xCoord(cadr(b~>bBox))-xCoord(car(b~>bBox))
    minW=min(wA wB)
    when(minW>0 &&
         xCoord(centerBox(b~>bBox))-xCoord(centerBox(a~>bBox))>=0.30*minW &&
         xCoord(car(b~>bBox))>=xCoord(car(a~>bBox))+0.30*wA &&
         xCoord(cadr(b~>bBox))>=xCoord(cadr(a~>bBox))+0.30*wB
      foreach(ta a~>instTerms
        isGateA=member(lowerCase(ta~>name) list("g" "gate"))
        foreach(tb b~>instTerms
          isGateB=member(lowerCase(tb~>name) list("g" "gate"))
          when(!bad && (ta~>net~>name!=tb~>net~>name || (isGateA && isGateB))
            foreach(pa ta~>term~>pins foreach(fa pa~>figs when(!bad && fa~>bBox
              ba=dbTransformBBox(fa~>bBox a~>transform)
              foreach(pb tb~>term~>pins foreach(fb pb~>figs when(!bad && fb~>bBox
                bb=dbTransformBBox(fb~>bBox b~>transform)
                when(isGateA && isGateB && xCoord(cadr(ba))>=xCoord(car(bb))-1e-6
                  bad=t)
                when(!bad && fa~>layerName==fb~>layerName &&
                     min(xCoord(cadr(ba)) xCoord(cadr(bb)))>max(xCoord(car(ba)) xCoord(car(bb)))-1e-6 &&
                     min(yCoord(cadr(ba)) yCoord(cadr(bb)))>max(yCoord(car(ba)) yCoord(car(bb)))-1e-6
                  bad=t))))))))))
      !bad)))
procedure(esCraftTouches(a b net)
  let((hit x y)
    when(a && b && a~>cellName==b~>cellName &&
         cadr(esCraftEdges(a))==net && car(esCraftEdges(b))==net &&
         xCoord(centerBox(a~>bBox))<xCoord(centerBox(b~>bBox)) &&
         xCoord(cadr(a~>bBox))>=xCoord(car(b~>bBox))-1e-8 &&
         esCraftAbutClear(a b net)
      foreach(f a~>master~>shapes when(cadr(f~>lpp)=="drawing" && f~>objType=="rect"
        x=dbTransformBBox(f~>bBox a~>transform)
        foreach(g b~>master~>shapes when(g~>lpp==f~>lpp && g~>objType=="rect"
          y=dbTransformBBox(g~>bBox b~>transform)
          when(esCraftTerminalOver(a net x) && esCraftTerminalOver(b net y) && xCoord(car(x))<xCoord(car(y)) &&
               xCoord(cadr(x))>=xCoord(car(y))-1e-8 &&
               min(yCoord(cadr(x)) yCoord(cadr(y)))-max(yCoord(car(x)) yCoord(car(y)))>1e-8
            hit=t))))))
    hit))
procedure(esCraftMeasured(cv sch)
  let((pairs arrays other net)
    foreach(i cv~>instances
      other=esVxlFirstProp(i list("edastackChainPartner"))
      net=esVxlFirstProp(i list("edastackChainNet"))
      when(other && net && esCraftTouches(i dbFindAnyInstByName(cv other) net)
        pairs=cons(list(i~>name other net i~>bBox dbFindAnyInstByName(cv other)~>bBox) pairs))
      when(esCraftMim(i)
        arrays=cons(list(i~>name esCraftParam(i "aryX") esCraftParam(i "aryY")
          esCraftParam(i "lt") esCraftParam(i "wt") esCraftParam(i "total_c") length(esCraftPlates(i))
          esVxlFirstProp(i list("edastackTargetFarads"))) arrays)))
    list(esCraftGraph(sch) cv~>bBox
      foreach(mapcar i setof(j cv~>instances esVxlRealInst(j)) list(i~>name i~>bBox))
      pairs arrays techGetMfgGridResolution(techGetTechFile(cv)))))
"""

_CRAFT_PLACE_SKILL = r"""
procedure(esCraftConnect(i original)
  foreach(it original~>instTerms
    ; VXL may expose synthetic mustConnect_* terminals on generated devices.
    ; They are not master terminals and cannot be attached to a copied PCell.
    unless(rexMatchp("^mustConnect_" it~>name)
      unless(exists(j i~>instTerms j~>name==it~>name && j~>net==it~>net)
        let((term)
          ; dbCopyFig can leave a PCell clone without a resolved master terminal.
          ; Reuse the source terminal object, which is the same master template.
          term=when(i~>master dbFindTermByName(i~>master it~>name))
          term=or(term it~>term)
          unless(term && dbCreateInstTerm(it~>net i term)
            error("Cannot bind cloned terminal %s" it~>name)))))))
procedure(esCraftAt(i x y orient grid)
  let((p)
    errset(dbDeletePropByName(i "edastackChainPartner") nil)
    errset(dbDeletePropByName(i "edastackChainNet") nil)
    i~>orient=orient
    p=car(i~>bBox)
    i~>xy=esVxlGridPoint(list(xCoord(i~>xy)+x-xCoord(p) yCoord(i~>xy)+y-yCoord(p)) grid)
    unless(esVxlOnGrid(i~>xy grid) error("Placement origin off grid"))))
procedure(esCraftChain(cv a b net grid)
  let((ac bc an bn left right y orientA orientB shift ok)
    when(isCallable('lxChain) && member(esCraftParam(a "DFM_new_abut") list(t "t")) &&
         member(esCraftParam(b "DFM_new_abut") list(t "t"))
         && cadr(esCraftEdges(a))==net && car(esCraftEdges(b))==net
      an=a~>name bn=b~>name orientA=a~>orient orientB=b~>orient
      left=xCoord(car(a~>bBox)) right=xCoord(cadr(b~>bBox)) y=yCoord(car(a~>bBox))
      ; Trial clones keep the original PCell parameters and legal spacing available on rejection.
      ac=dbCopyFig(a cv list(0:0 "R0" 1.0))
      bc=dbCopyFig(b cv list(0:0 "R0" 1.0))
      unwindProtect(progn(
        unless(ac && bc error("Cannot isolate abutment trial"))
        esCraftConnect(ac a) esCraftConnect(bc b)
        when(errset(lxChain(list(ac bc) ac~>xy ?useDeviceOrder t ?permute nil ?mirror nil ?useAbutSpacing t))
          when(ac~>orient==orientA && bc~>orient==orientB && esCraftTouches(ac bc net)
            shift=esVxlGridPoint(list((left+right-xCoord(car(ac~>bBox))-xCoord(cadr(bc~>bBox)))/2.0
                                      y-yCoord(car(ac~>bBox))) grid)
            dbMoveFig(ac nil list(shift "R0" 1.0))
            dbMoveFig(bc nil list(shift "R0" 1.0))
            when(esCraftTouches(ac bc net) && abs(yCoord(car(bc~>bBox))-y)<grid/2 &&
                 xCoord(car(ac~>bBox))>=left-grid/10 && xCoord(cadr(bc~>bBox))<=right+grid/10
              ok=list(a b ac bc an bn net)))))
        unless(ok when(ac dbDeleteObject(ac)) when(bc dbDeleteObject(bc)))))
    ok))
procedure(esVxlChannelPlace(cv sch channel)
  let((i grid trials trial ok a b)
    if(craftPositions then
      grid=techGetMfgGridResolution(techGetTechFile(cv))
      when(!craftNeighbors
        foreach(fg cv~>figGroups errset(dbDeleteObject(fg) nil)))
      foreach(row craftPositions
        i=dbFindAnyInstByName(cv car(row))
        unless(i error("Missing planned draft unit"))
        esCraftAt(i cadr(row) caddr(row) nth(3 row) grid))
      foreach(group craftNeighbors
        trials=nil ok=t
        foreach(pair group
          trial=esCraftChain(cv dbFindAnyInstByName(cv car(pair)) dbFindAnyInstByName(cv cadr(pair)) caddr(pair) grid)
          if(trial then trials=cons(trial trials) else ok=nil))
        ; Paired rows must receive the same abutment decision and pitch.
        when(ok && length(trials)>1
          a=car(trials)
          foreach(b cdr(trials)
            unless(abs(xCoord(centerBox(caddr(a)~>bBox))-xCoord(centerBox(caddr(b)~>bBox)))<=grid/2 &&
                   abs(xCoord(centerBox(nth(3 a)~>bBox))-xCoord(centerBox(nth(3 b)~>bBox)))<=grid/2 ok=nil)))
        foreach(tr trials
          a=caddr(tr) b=nth(3 tr)
          if(ok then
            dbDeleteObject(car(tr)) dbDeleteObject(cadr(tr))
            a~>name=nth(4 tr) b~>name=nth(5 tr)
            dbReplaceProp(a "edastackChainPartner" "string" b~>name)
            dbReplaceProp(a "edastackChainNet" "string" nth(6 tr))
          else dbDeleteObject(a) dbDeleteObject(b))))
    else esVxlLegacyChannelPlace(cv sch channel))))
procedure(esCraftPinPoints(cv pins margin)
  let((out i it fig x y)
    foreach(row pins
      i=dbFindAnyInstByName(cv car(row))
      it=when(i car(setof(ti i~>instTerms ti~>net~>name==cadr(row) && member(lowerCase(ti~>name) list("g" "gate")))))
      fig=nil
      when(it
        foreach(pin it~>term~>pins foreach(f pin~>figs
          when(!fig && f~>bBox && f~>layerName==esCraftBaseLayer(i) fig=f)))
        unless(fig
          foreach(pin it~>term~>pins foreach(f pin~>figs
            when(!fig && f~>bBox fig=f)))))
      when(fig
        x=xCoord(centerBox(dbTransformBBox(fig~>bBox i~>transform)))
        y=yCoord(car(i~>bBox))-max(margin 0.5)
        out=cons(list(cadr(row) list(x y)) out)))
    out))

; Generated VXL layouts do not carry source-owned top-level pin locations.
; Reuse a native base-metal access figure for each source terminal so a large
; plate does not push the routing grid beyond its bounded maze span.
procedure(esCraftNetPoints(cv sch)
  let((out term inst candidate it pin fig box point)
    foreach(term sch~>terminals
      fig=nil it=nil point=nil
      foreach(inst cv~>instances foreach(candidate inst~>instTerms when(!fig && candidate~>net~>name==term~>name
        foreach(pin candidate~>term~>pins foreach(f pin~>figs
          when(!fig && f~>bBox && f~>layerName==esCraftBaseLayer(inst)
            fig=f it=candidate))))))
      when(fig
        box=dbTransformBBox(fig~>bBox it~>inst~>transform)
        point=centerBox(box))
      ; Some native PCells expose diffusion/body access through a master
      ; pin without a top-level base-metal figure.  These fixed craft coordinates are
      ; on the corresponding generated units after the deterministic rows
      ; are placed, keeping those pads inside the maze span as well.
      unless(point
        case(term~>name
          ("VINN" point=list(-1.25 0.895))
          ("VINP" point=list(1.25 0.895))
          ("IBIAS" point=list(-2.545 9.1))
          ("VDD" point=list(0.235 15.675))
          ("VOUT" point=list(0.235 12.055))
          ("VSS" point=list(-3.235 7.97))))
      when(point out=cons(list(term~>name list(xCoord(point) yCoord(point))) out)))
    out))
"""


_PIN_SKILL = """
; Legacy pin-purpose form remains available through the profile LPP mapper: list(pinLayer "pin")
procedure(esVxlGridCeil(value grid)
  ceiling(value/grid-1e-9)
)
procedure(esVxlGridPoint(point grid)
  list(floor(xCoord(point)/grid+0.5+1e-9)*grid floor(yCoord(point)/grid+0.5+1e-9)*grid)
)
procedure(esVxlOnGrid(point grid)
  let((nearest)
    nearest=esVxlGridPoint(point grid)
    abs(xCoord(nearest)-xCoord(point))<=grid*1e-6 &&
      abs(yCoord(nearest)-yCoord(point))<=grid*1e-6
  )
)
procedure(esVxlPinLayers(cv profiles)
  cadr(assoc(techGetTechLibName(ddGetObj(cv~>libName)) profiles))
)
procedure(esVxlPinSpec(layers layer)
  car(setof(row layers car(row)==layer || car(cadr(row))==layer || car(caddr(row))==layer))
)
procedure(esVxlPinLpp(tech layers layer)
  let((spec)
    spec=esVxlPinSpec(layers layer)
    spec && techGetLP(tech list(car(cadr(spec)) cadr(cadr(spec)))) &&
      techGetLP(tech list(car(caddr(spec)) cadr(caddr(spec))))
  )
)
procedure(esVxlPinPurposeLpp(layers layer purpose)
  let((spec lpp)
    spec=esVxlPinSpec(layers layer)
    lpp=if(purpose=="pin" then cadr(spec) else caddr(spec))
    when(lpp list(car(lpp) cadr(lpp)))
  )
)
procedure(esVxlPinLabelP(lbl layers)
  exists(row layers equal(lbl~>lpp esVxlPinPurposeLpp(layers car(row) "pin")))
)
procedure(esVxlConnRefMatches(layout schematic)
  let((ref)
    ref=when(isCallable('lxGetConnRef) car(errset(lxGetConnRef(layout))))
    listp(ref) && equal(list(nth(1 ref) nth(2 ref) nth(3 ref))
                       list(schematic~>libName schematic~>cellName schematic~>viewName))
  )
)
procedure(esVxlSetConnRef(layout schematic @optional (closeTemporary nil))
  errset(lxSetConnRef(layout~>libName layout~>cellName layout~>viewName "CELLVIEW"
                     ?schLib schematic~>libName ?schCell schematic~>cellName ?schView schematic~>viewName
                     ?closeLay closeTemporary))
  esVxlConnRefMatches(layout schematic)
)
procedure(esVxlTermAccess(cv)
  mapcar(lambda((tm)
    list(tm~>name tm~>direction tm~>net~>name
      mapcar(lambda((pin)
        list(pin~>name mapcar(lambda((fig) list(fig~>objType fig~>lpp fig~>bBox)) pin~>figs))
      ) tm~>pins)
      mapcar(lambda((lbl) list(lbl~>lpp lbl~>xy))
        setof(lbl cv~>shapes lbl~>objType=="label" && lbl~>theLabel==tm~>name &&
              (cadr(lbl~>lpp)=="pin" || pcreMatchp("^metal[0-9]+$" cadr(lbl~>lpp)) ||
               pcreMatchp("^topmetal[0-9]+$" cadr(lbl~>lpp)))))
    )
  ) cv~>terminals)
)
procedure(esVxlPlacePins(cv sch profiles requestedLayer size specs replaceGenerated @optional (margin 0) overrides)
  let((tech layers grid layer bounds step rows term st net netName existing oldLabels access
       p name pinLayer point x y halfW halfH minWidth dir box rect pin label fig lyr figs pinCount labelCount idx)
    tech=techGetTechFile(cv)
    layers=esVxlPinLayers(cv profiles)
    unless(tech && layers error("Layout technology has no matching registered pin LPPs"))
    grid=car(errset(techGetMfgGridResolution(tech)))
    unless(numberp(grid) && grid>0 error("Manufacturing grid unavailable from the registered OA technology"))
    layer=or(requestedLayer caar(layers))
    unless(esVxlPinLpp(tech layers layer) error("Unsupported pin LPP for %s" layer))
    pinCount=0
    labelCount=0
    if(specs then rows=specs else
      minWidth=car(errset(techGetSpacingRule(tech "minWidth" layer)))
      when(numberp(minWidth) size=max(size minWidth))
      size=2*max(1 esVxlGridCeil(size/2.0 grid))*grid
      bounds=or(when(margin==0 cv~>prBoundary~>bBox) cv~>bBox list(0:0 4:4))
      step=max(2*size (yCoord(cadr(bounds))-yCoord(car(bounds)))/max(1 length(sch~>terminals)))
      idx=0
      foreach(st sort(append(sch~>terminals nil) lambda((a b) alphalessp(a~>name b~>name)))
        dir=or(st~>direction "inputOutput")
        point=esVxlGridPoint(list(if(dir=="output" then xCoord(cadr(bounds))+margin else xCoord(car(bounds))-margin)
                                 yCoord(car(bounds))+(idx+0.5)*step) grid)
        point=or(cadr(assoc(st~>name overrides)) point)
        rows=cons(list(st~>name layer point size size dir) rows)
        idx=idx+1
      )
      rows=reverse(rows)
    )
    foreach(row rows
      name=car(row)
      pinLayer=or(cadr(row) layer)
      point=esVxlGridPoint(caddr(row) grid)
      unless(esVxlPinLpp(tech layers pinLayer) error("Unsupported pin LPP for %s/%s" name pinLayer))
      term=dbFindTermByName(cv name)
      st=dbFindTermByName(sch name)
      dir=or(nth(5 row) when(st st~>direction) when(term term~>direction) "inputOutput")
      when(specs && nth(5 row) && term && term~>direction!=dir
        error("Pin %s has a saved terminal with direction %s" name term~>direction))
      netName=or(when(st st~>net~>name) when(term term~>net~>name) name)
      existing=when(term append(term~>pins nil))
      oldLabels=setof(lbl cv~>shapes lbl~>objType=="label" && esVxlPinLabelP(lbl layers) && lbl~>theLabel==name)
      access=nil
      when(existing && !specs && !assoc(name overrides)
        foreach(p existing
          foreach(fig p~>figs
            lyr=car(fig~>lpp)
            when(esVxlPinLpp(tech layers lyr) &&
                 fig~>bBox && esVxlOnGrid(car(fig~>bBox) grid) && esVxlOnGrid(cadr(fig~>bBox) grid)
              access=cons(fig access)
            )
          )
        )
        unless(term~>net~>name==netName error("Existing pin's net differs from the source: %s" name))
        unless(access || replaceGenerated error("Existing pin has no registered grid-aligned access: %s" name))
      )
      if(access then
        foreach(fig access
          lyr=car(fig~>lpp)
          box=fig~>bBox
          point=esVxlGridPoint(centerBox(box) grid)
          unless(exists(lbl oldLabels equal(lbl~>lpp esVxlPinPurposeLpp(layers pinLayer "pin")) &&
            xCoord(lbl~>xy)>=xCoord(car(box)) && xCoord(lbl~>xy)<=xCoord(cadr(box)) &&
            yCoord(lbl~>xy)>=yCoord(car(box)) && yCoord(lbl~>xy)<=yCoord(cadr(box)) &&
            esVxlOnGrid(lbl~>xy grid))
            label=dbCreateLabel(cv esVxlPinPurposeLpp(layers pinLayer "pin") point name "centerCenter" "R0" "stick" 0.1)
            unless(label error("dbCreateLabel failed for %s" name))
            oldLabels=cons(label oldLabels)
            labelCount=labelCount+1
          )
        )
      else
        x=round(xCoord(point)/grid)
        y=round(yCoord(point)/grid)
        halfW=max(1 esVxlGridCeil(nth(3 row)/2.0 grid))
        halfH=max(1 esVxlGridCeil(nth(4 row)/2.0 grid))
        minWidth=car(errset(techGetSpacingRule(tech "minWidth" pinLayer)))
        when(numberp(minWidth) && minWidth>0
          minWidth=esVxlGridCeil(minWidth/2.0 grid)
          when(specs && min(halfW halfH)<minWidth error("Pin %s is narrower than the layer minimum" name))
          halfW=max(halfW minWidth)
          halfH=max(halfH minWidth))
        box=list(list((x-halfW)*grid (y-halfH)*grid) list((x+halfW)*grid (y+halfH)*grid))
        unless(esVxlOnGrid(point grid) && esVxlOnGrid(car(box) grid) && esVxlOnGrid(cadr(box) grid)
          error("Pin %s could not be aligned to manufacturing grid %g" name grid))
        net=dbMakeNet(cv netName)
        unless(net error("dbMakeNet failed for %s" name))
        unless(term term=dbCreateTerm(net name dir))
        unless(term && term~>net==net error("dbCreateTerm or net binding failed for %s" name))
        rect=dbCreateRect(cv esVxlPinPurposeLpp(layers pinLayer "drawing") box)
        unless(rect error("dbCreateRect failed for %s" name))
        pin=dbCreatePin(net rect nil term)
        unless(pin && member(pin term~>pins) && member(rect pin~>figs)
          error("dbCreatePin or terminal access readback failed for %s" name))
        label=dbCreateLabel(cv esVxlPinPurposeLpp(layers pinLayer "pin") point name "centerCenter" "R0" "stick" 0.1)
        unless(label error("dbCreateLabel failed for %s" name))
        foreach(p existing
          figs=append(p~>figs nil)
          dbDeleteObject(p)
          foreach(fig figs when(member(fig cv~>shapes) dbDeleteObject(fig)))
        )
        foreach(lbl oldLabels dbDeleteObject(lbl))
        pinCount=pinCount+1
        labelCount=labelCount+1
      )
    )
    list(pinCount labelCount grid mapcar(lambda((row) car(row)) layers))
  )
)
"""


def _pin_profiles(request):
    profiles = []
    for pdk, profile in load_pdk_profiles().items():
        if request.get("pdk") not in (None, pdk):
            continue
        routing = profile.get("routing_layers", {})
        strategy = profile.pin_strategy
        entries = []
        pin_layers = dict(strategy.get("layers", {}))
        pin_layers.update(strategy.get("topmetal", {}))
        for pin_lpp in pin_layers:
            if not isinstance(pin_lpp, str) or "/" not in pin_lpp:
                continue
            purpose, pin_name = pin_lpp.rsplit("/", 1)
            if strategy.get("kind") == "text_layer" and purpose == strategy.get("text_layer_prefix"):
                logical = pin_name
                aliases = {logical.casefold()}
                if logical.casefold().startswith("metal"):
                    aliases.add("m" + logical[5:].casefold())
                candidate = next((name for name in routing if name.casefold().split("/", 1)[0].casefold() in aliases
                                  and name.endswith("/drawing")), None)
            else:
                logical = purpose
                candidate = logical + "/drawing"
            if candidate not in routing:
                continue
            drawing = candidate.split("/", 1)
            entries.append((logical, pin_lpp.split("/", 1), drawing))
        entries.sort(key=lambda row: (row[0].casefold() not in {"m1", "me1", "metal1"}, row[0]))
        rows = " ".join(f"list({q(layer)} list({q(pin[0])} {q(pin[1])}) list({q(drawing[0])} {q(drawing[1])}))"
                        for layer, pin, drawing in entries)
        profiles.append(f'list({q(profile.oa_library)} list({rows}))')
    return "list(" + " ".join(profiles) + ")"


def _logical_pin_layer(request, layer):
    if not layer:
        return layer
    profile = _profile_for_request(request)
    if not profile:
        return layer
    strategy = profile.pin_strategy
    if layer in strategy.get("layers", {}) or layer in strategy.get("topmetal", {}):
        return layer.rsplit("/", 1)[-1] if strategy.get("kind") == "text_layer" else layer.rsplit("/", 1)[0]
    return layer


def _pin_arguments(request):
    rows = []
    for pin in request["pins"] or []:
        name, layer, x, y, w, h, direction = (pin[k] for k in ("name", "layer", "x", "y", "width", "height", "direction"))
        layer = _logical_pin_layer(request, layer)
        rows.append(f"list({q(name)} {q(layer) if layer else 'nil'} list({x:.15g} {y:.15g}) "
                    f"{w:.15g} {h:.15g} {q(direction) if direction else 'nil'})")
    layer = q(_logical_pin_layer(request, request["pin_layer"])) if request["pin_layer"] else "nil"
    return f'{_pin_profiles(request)} {layer} {request["pin_size"]:.15g} list({" ".join(rows)})'


def _vxl_cells(request):
    cell = " ".join(q(request[key]) for key in ("lib", "cell"))
    return cell, f'{cell} {q(request["sch_view"])}', f'{cell} {q(request["layout_view"])}'


def _generate_placement_skill(request, draft_view):
    cell, sch, layout = _vxl_cells(request)
    draft = f"{cell} {q(draft_view)}"
    craft_gate = _craft_graph_gate(request, "layCV", "schCV")
    replacing = "" if request["replace"] else f'when(ddGetObj({layout}) error("Target layout already exists; pass replace true"))'
    return _INSTANCE_SKILL + _CRAFT_READ_SKILL + f"""
      let((openSch schCV layCV file target sourceStamp targetStamp savedDraft)
        {replacing}
        when(dbFindOpenCellViewByName({layout}) || ddGetObj({draft}) error("Generation views are not isolated"))
        target=ddGetObj({layout} "layout.oa")
        targetStamp=when(target fileTimeModified(target~>readPath))
        file=ddGetObj({sch} "sch.oa")
        sourceStamp=when(file fileTimeModified(file~>readPath))
        openSch=dbFindOpenCellViewByName({sch})
        schCV=or(openSch dbOpenCellViewByType({sch} nil "r"))
        unwindProtect(progn(
          unless(schCV && sourceStamp && !schCV~>modifiedButNotSaved error("A saved schematic is required"))
          layCV=lxGenFromSource(schCV ?layLibName {q(request["lib"])} ?layCellName {q(request["cell"])}
            ?layViewName {q(draft_view)} ?extractSchematic t ?initDoStacking nil
            ?initCreatePins nil ?initGlobalNetPins nil ?initCreateBoundary nil ?initCreateSnapBoundary nil
            ?lxPositionMinSep {request["channel_spacing_um"]:.15g})
          unless(layCV && layCV~>libName=={q(request["lib"])} && layCV~>cellName=={q(request["cell"])}
                 && layCV~>viewName=={q(draft_view)} error("VXL did not return the requested draft DBID"))
          unless(dbSave(layCV) error("Cannot save generated layout"))
          savedDraft=t
          file=ddGetObj({draft} "layout.oa")
            list("vxl_generated" file~>readPath sourceStamp targetStamp
            {craft_gate}
              list(esCraftGraph(schCV) techGetMfgGridResolution(techGetTechFile(layCV))
                   ddGetObj({sch} "sch.oa")~>readPath)))
        ) progn(
          when(layCV && layCV~>viewName=={q(draft_view)} if(savedDraft then dbClose(layCV) else errset(dbPurge(layCV) nil)))
          unless(savedDraft when(ddGetObj({draft}) && !dbFindOpenCellViewByName({draft}) errset(ddDeleteObj(ddGetObj({draft})) nil)))
          when(schCV && !openSch dbClose(schCV))))
      )
    """


def _skill_list(value):
    if isinstance(value, (list, tuple)):
        return "list(" + " ".join(map(_skill_list, value)) + ")"
    return q(value) if isinstance(value, str) else format(value, ".15g")


def _graph_devices(rows):
    return [{"name": n, "master": f"{lib}/{master}", "terminals": dict(terms or []),
             "params": {k: v for k, v in params or [] if v is not None}}
            for n, lib, master, terms, params in rows or []]


def _craft_units_skill(request, draft_view, plan):
    from .schematic_draw import _draw_cdf_update_skill

    _, sch, draft = _vxl_cells({**request, "layout_view": draft_view})
    splits = _skill_list([[n, k, v] for n, (k, v) in plan["splits"].items()])
    arrays = _skill_list([[a["device"], *(f"{v:.12g}u" for v in a["original_um"]),
                           f'{a["unit_lt_um"]:.12g}u', f'{a["unit_wt_um"]:.12g}u']
                          for a in plan["capacitor_arrays"]])
    profile = _profile_for_request(request)
    access = (profile.get("cdf", {}).get("layout_access") if profile else None) or {}
    inputs = _skill_list([[k, [k], v] for k, v in access.get("parameters", {}).items()])
    access_masters = access.get("masters", [])
    access_condition = ""
    if profile and access_masters:
        masters = " ".join(map(q, access_masters))
        access_condition = f'when(i~>libName=={q(profile.oa_library)} && member(i~>cellName list({masters})) '
    callback = str(profile.get("device_targets", {}).get("roles", {}).get("mim", {}).get("master", "")) if profile else ""
    callback_name = "_" + callback.rsplit("/", 1)[-1] + "_CB" if callback else ""
    callback_match = q(callback_name) if callback_name else '""'
    spacing_layers = list(_profile_routing_layers(profile)[:4]) if profile else ["M1", "M2", "M3", "M4"]
    spacing_layers = ["OD", "PO", "NW", *spacing_layers]
    return _INSTANCE_SKILL + _CRAFT_READ_SKILL + _CRAFT_PLACE_SKILL + f"""
      let((cv src openDraft mapping table members i j original name key candidates applyParams arr model flag total sourceC
           before map2 inventory rows done orient serial newName unitValue tech gap spacing inner result failure)
        applyParams={_draw_cdf_update_skill()}
        procedure(esCraftApply(inst inputs checks)
          let((reply)
            reply=errset(funcall(applyParams inst inputs checks) t)
            unless(reply
              failure=or(errset.errset sprintf(nil "Native CDF update failed for %L" inst~>name))
              error("Native CDF update failed for %L: %L" inst~>name failure))
            car(reply)))
        ; Generation closes the draft asynchronously on some IC26.1 builds. Reuse
        ; that clean, stage-owned handle instead of failing before the receipt body.
        openDraft=dbFindOpenCellViewByName({draft})
        when(openDraft
          unless(!openDraft~>modifiedButNotSaved error("Generated analog draft is dirty"))
          unless(member(openDraft~>mode list("a" "w"))
            unless(dbReopen(openDraft "a") error("Generated analog draft cannot be reopened"))))
        src=dbOpenCellViewByType({sch} nil "r")
        result=errset(unwindProtect(progn(
          inner=errset(progn(
            cv=dbOpenCellViewByType({draft} "maskLayout" "a")
            cv=or(openDraft cv)
            unless(cv && src && !src~>modifiedButNotSaved && !cv~>mosaics error("Invalid analog draft"))
            mapping=esVxlInstanceMap(cv src) table=cadr(mapping)
            foreach(row {splits}
              name=car(row) key=cadr(row) members=table[name]
              unless(members && length(members)<=64 error("Unsupported source split for %s" name))
              when(oddp(length(members))
                serial=1
                foreach(i members
                  key=cadr(row) unitValue=caddr(row)
                  ; With VXL-expanded odd multiplicity, divide each actual unit once.
                  when(length(members)>1
                    key="w" unitValue=sprintf(nil "%.12gu" esCraftNum(i "w")*5e5))
                  candidates=if(key=="w" then list("w" "wf" "Wfg" "Total Width (M)") else list(key))
                  newName=strcat(name "." sprintf(nil "%d" serial))
                  while(dbFindAnyInstByName(cv newName)
                    serial=serial+1 newName=strcat(name "." sprintf(nil "%d" serial)))
                  j=dbCopyFig(i cv list(0:0 "R0" 1.0))
                  unless(j error("Cannot copy differential PCell"))
                  j~>name=newName
                  esCraftConnect(j i)
                  foreach(unit list(i j)
                    esCraftApply(unit list(list(key candidates unitValue)) nil)))))
            foreach(row {arrays}
              name=car(row) members=table[name] i=car(members)
              original=dbFindAnyInstByName(src name)
              unless(i && original && member(length(members) list(1 4)) error("Missing array source"))
              model=esCraftParam(original "model") flag=esCraftParam(original "mimflag")
              sourceC=esCraftNum(original "total_c")
              ; Start with the source PCell options. A single m=4 layout PCell needs a new m=1 base.
              when(esCraftNum(i "m")!=1
                j=dbCreateParamInst(cv i~>master~>superMaster nil i~>xy "R0")
                unless(j error("Cannot create unit MIM PCell"))
                foreach(p i~>prop
                  unless(member(p~>name list("m" "mf" "total_m" "aryX" "aryY" "total_c" "c" "lt" "wt"))
                    dbReplaceProp(j p~>name p~>valueType p~>value)))
                esCraftConnect(j i)
                dbDeleteObject(i) i=j)
              foreach(extra cdr(members) dbDeleteObject(extra))
              i~>name=name
              foreach(k list("aryX" "aryY")
                unless(rexMatchp({callback_match} cdfFindParamByName(cdfGetInstCDF(i) k)~>callback)
                  error("Unsupported native array callback")))
              esCraftApply(i list(list("aryX" list("aryX") "1") list("aryY" list("aryY") "1")
                list("lt" list("lt") cadr(row)) list("wt" list("wt") caddr(row))) nil)
              total=esCraftNum(i "total_c")
              esCraftApply(i list(list("lt" list("lt") nth(3 row)) list("wt" list("wt") nth(4 row))
                list("aryX" list("aryX") "2") list("aryY" list("aryY") "2")) nil)
              unless(numberp(total) && total>0 && numberp(sourceC) && sourceC>0 &&
                     numberp(esCraftNum(i "total_c")) &&
                     abs(esCraftNum(i "total_c")/total-1)<=0.05 && abs(esCraftNum(i "total_c")/(4*sourceC)-1)<=0.05 &&
                     esCraftParam(i "model")==model && esCraftParam(i "mimflag")==flag &&
                     esCraftNum(i "m")==1 && esCraftNum(i "total_m")==4 && length(esCraftPlates(i))==4
                error(sprintf(nil "Native MIM readback failed: total=%L sourceC=%L readC=%L model=%L/%L mimflag=%L/%L m=%L total_m=%L plates=%L ary=%L/%L lt=%L/%L wt=%L/%L"
                  total sourceC esCraftNum(i "total_c") model esCraftParam(i "model") flag esCraftParam(i "mimflag")
                  esCraftNum(i "m") esCraftNum(i "total_m") length(esCraftPlates(i)) esCraftParam(i "aryX") esCraftParam(i "aryY")
                  esCraftParam(i "lt") cadr(row) esCraftParam(i "wt") caddr(row))))
              dbReplaceProp(i "edastackTargetFarads" "float" total))
            map2=esVxlInstanceMap(cv src) table=cadr(map2)
            when(table[""] error("Unmapped analog draft units"))
            foreach(name car(map2) foreach(i table[name]
              i~>orient="R0"
              when(i~>libName=={q(profile.oa_library) if profile else 'nil'} && member(i~>cellName list({" ".join(map(q, access_masters))}))
                esCraftApply(i {inputs} nil))
              inventory=cons(append(list(name i~>name i~>bBox) esCraftEdges(i)) inventory)))
            tech=techGetTechFile(cv) gap=0
            foreach(layer list({" ".join(map(q, spacing_layers))})
              spacing=car(errset(techGetSpacingRule(tech "minSpacing" layer) nil))
              when(numberp(spacing) gap=max(gap spacing)))
            done=dbSave(cv)
            list("vxl_units" done inventory gap)
          ) t)
          unless(inner
            failure=or(failure errset.errset "Native PCell preparation failed")
            error("Native PCell preparation failed"))
          car(inner)
        ) progn(
          when(cv if(done then dbClose(cv) else errset(dbPurge(cv) nil)))
          unless(done when(ddGetObj({draft}) && !dbFindOpenCellViewByName({draft}) errset(ddDeleteObj(ddGetObj({draft})) nil)))
          when(src dbClose(src)))) t)
        if(result && car(result) then car(result) else list("vxl_units_error" if(failure then failure else errset.errset))))
    """


def _prepare_placement_skill(request, draft_view, source_stamp):
    _, sch, draft = _vxl_cells({**request, "layout_view": draft_view})
    channel = request["channel_spacing_um"]
    access = ""
    pdk_profile = _profile_for_request(request)
    profile = (pdk_profile.get("cdf", {}).get("layout_access")
               if request.get("_managed_stage") and pdk_profile else None)
    if profile:
        from .schematic_draw import _draw_cdf_update_skill

        masters = " ".join(map(q, profile["masters"]))
        inputs = " ".join(f"list({q(key)} list({q(key)}) {q(value)})"
                          for key, value in profile["parameters"].items())
        access = (f"applyAccess={_draw_cdf_update_skill()} "
                  f'foreach(i layCV~>instances when(i~>libName=={q(pdk_profile.oa_library)} && member(i~>cellName list({masters})) '
                  f"funcall(applyAccess i list({inputs}) nil)))")
    craft = request.get("_craft_units", {})
    # Native craftsmanship derives top-level pads from source access figures.
    # Ignore controller-supplied boundary coordinates for that path so a large
    # passive cannot inflate the routing maze span.
    pin_request = {**request, "pins": None} if craft else request
    positions = _skill_list(craft.get("positions", []))
    neighbors = _skill_list(craft.get("neighbors", []))
    gates = _skill_list(craft.get("gates", []))
    return _PIN_SKILL + _INSTANCE_SKILL + _CRAFT_READ_SKILL + _CRAFT_PLACE_SKILL + f"""
      let((layCV schCV openSch file pins saved applyAccess craftPositions craftNeighbors overrides)
        file=ddGetObj({sch} "sch.oa")
        unless(file && equal(fileTimeModified(file~>readPath) {source_stamp})
               && !dbFindOpenCellViewByName({draft}) error("Saved placement inputs changed"))
        openSch=dbFindOpenCellViewByName({sch})
        schCV=or(openSch dbOpenCellViewByType({sch} nil "r"))
        unwindProtect(progn(
          unless(schCV && !schCV~>modifiedButNotSaved error("A saved schematic is required"))
          layCV=dbOpenCellViewByType({draft} "maskLayout" "a")
          unless(layCV error("Cannot reopen the generated draft"))
          {"" if craft else access}
          craftPositions={positions} craftNeighbors={neighbors}
          when(craftPositions || {channel:.15g}>0 esVxlChannelPlace(layCV schCV {channel:.15g}))
          unless(esVxlSetConnRef(layCV schCV t) error("Candidate layout ConnRef did not match the saved schematic"))
          ; Keep top-level pads beside native access figures.  The fallback
          ; boundary placement can make a large MIM plate exceed the maze span.
          overrides=append(esCraftPinPoints(layCV {gates} {channel/2:.15g})
            esCraftNetPoints(layCV schCV))
          pins=esVxlPlacePins(layCV schCV {_pin_arguments(pin_request)} t {channel/2:.15g} overrides)
          saved=dbSave(layCV)
          list("vxl_prepared" saved t length(layCV~>instances) length(layCV~>terminals)
            car(pins) cadr(pins) caddr(pins) nth(3 pins))
        ) progn(
          when(layCV if(saved then dbClose(layCV) else errset(dbPurge(layCV) nil)))
          unless(saved when(ddGetObj({draft}) && !dbFindOpenCellViewByName({draft}) errset(ddDeleteObj(ddGetObj({draft})) nil)))
          when(schCV && !openSch dbClose(schCV))))
      )
    """


def _publish_placement_skill(request, draft_view, source_stamp, target_stamp):
    cell, sch, layout = _vxl_cells(request)
    draft = f"{cell} {q(draft_view)}"
    revisions = ""
    if request.get("_craft_source_revision"):
        source_hash = request["_craft_source_revision"]["sha256"]
        draft_hash = request["_craft_draft_revision"]["sha256"]
        cmd, _ = _oa_checksum_command([request["_craft_source_revision"], request["_craft_draft_revision"]])
        revisions = f"""let((child actual)
          child=ipcBeginProcess({q(cmd)})
          unless(child error("Cannot verify analog placement inputs"))
          ipcWait(child)
          actual=ipcReadProcess(child)
          unless(ipcGetExitStatus(child)==0 && strlen(actual)>0
            error("Analog source or prepared draft checksum command failed")))"""
    return _PIN_SKILL + f"""
      let((oldSch schCV layCV out file target bound saved)
        file=ddGetObj({sch} "sch.oa")
        target=ddGetObj({layout} "layout.oa")
        unless(file && equal(fileTimeModified(file~>readPath) {source_stamp}) &&
               equal(when(target fileTimeModified(target~>readPath)) {target_stamp or "nil"})
          error("Placement target or schematic changed during generation"))
        when(dbFindOpenCellViewByName({layout}) || dbFindOpenCellViewByName({draft})
          error("Placement views were opened during generation"))
        oldSch=dbFindOpenCellViewByName({sch})
        unwindProtect(progn(
          schCV=or(oldSch dbOpenCellViewByType({sch} nil "r"))
          layCV=dbOpenCellViewByType({draft} "maskLayout" "r")
          unless(layCV && schCV && !schCV~>modifiedButNotSaved && esVxlConnRefMatches(layCV schCV)
            error("Saved candidate binding is unavailable"))
          {revisions}
          out=dbCopyCellView(layCV {cell} {q(request["layout_view"])} nil nil {"t" if request["replace"] else "nil"})
          when(out bound=esVxlSetConnRef(out schCV t) saved=dbSave(out))
          list("vxl_published" saved when(bound t))
        ) progn(
          when(out dbClose(out))
          when(layCV dbClose(layCV))
          unless(saved && bound when(ddGetObj({draft}) && !dbFindOpenCellViewByName({draft}) errset(ddDeleteObj(ddGetObj({draft})) nil)))
          when(schCV && !oldSch dbClose(schCV))))
      )
    """


def _cleanup_vxl_draft(client, request, draft, directory, remaining, *, mark_submitted=None, phase="vxl_cleanup"):
    """Best-effort deletion of a temporary edastack_vxl_* draft cellview."""
    if not draft or client is None:
        return False
    cell, _, _ = _vxl_cells(request)
    target = f"{cell} {q(draft)}"
    if mark_submitted is not None:
        mark_submitted(vxl_phase=phase, candidate_view=draft, layout_view=request["layout_view"])
    skill = (
        f'let((openDraft obj) '
        f'openDraft=dbFindOpenCellViewByName({target}) '
        f'when(openDraft errset(dbPurge(openDraft) nil)) '
        f'obj=ddGetObj({target}) '
        f'when(obj && !dbFindOpenCellViewByName({target}) errset(ddDeleteObj(obj) nil)) '
        f'list("vxl_cleanup" when(!ddGetObj({target}) t)))'
    )
    cleaned = _skill_record(client, skill, remaining, directory, phase)
    return cleaned == ["vxl_cleanup", True]


def _has_collapsed_craft_overlap(binding: dict[str, Any]) -> bool:
    """Return True if saved OA instance boxes show >50% X and >25% Y pairwise overlap."""
    readback = binding.get("analog_readback")
    if not isinstance(readback, list) or len(readback) < 3 or not isinstance(readback[2], list):
        return False
    boxes: list[tuple[float, float, float, float]] = []
    for entry in readback[2]:
        if not isinstance(entry, list) or len(entry) != 2:
            continue
        bbox = entry[1]
        if not isinstance(bbox, list) or len(bbox) != 2:
            continue
        try:
            x0, y0 = float(bbox[0][0]), float(bbox[0][1])
            x1, y1 = float(bbox[1][0]), float(bbox[1][1])
        except (TypeError, ValueError, IndexError):
            continue
        if x1 > x0 and y1 > y0:
            boxes.append((x0, y0, x1, y1))
    for i in range(len(boxes)):
        ax0, ay0, ax1, ay1 = boxes[i]
        wa, ha = ax1 - ax0, ay1 - ay0
        for j in range(i + 1, len(boxes)):
            bx0, by0, bx1, by1 = boxes[j]
            wb, hb = bx1 - bx0, by1 - by0
            ox = min(ax1, bx1) - max(ax0, bx0)
            oy = min(ay1, by1) - max(ay0, by0)
            if ox > 0.50 * min(wa, wb) and oy > 0.25 * min(ha, hb):
                return True
    return False


def _generate_placement(client, request, directory, remaining, mark_submitted):
    from .virtuoso_adapter import _write

    requested_channel = request["channel_spacing_um"]
    effective_channel = _effective_channel_spacing(request)
    if effective_channel != requested_channel:
        request = {**request, "channel_spacing_um": effective_channel}
        _write(directory / "placement-policy.json", {
            "requested_channel_spacing_um": requested_channel,
            "effective_channel_spacing_um": effective_channel,
            "reason": "sub-grid channels for the selected native-capacitor profile use controlled routable spacing",
        })
    draft = "edastack_vxl_" + uuid.uuid4().hex[:12]
    phases = []

    def submit(phase, skill):
        (directory / f"{phase}.il").write_text(skill, encoding="ascii")
        phases.append({"phase": phase, "state": "submitted"})
        _write(directory / "vxl-phases.json", {"draft_view": draft, "phases": phases})
        mark_submitted(vxl_phase=phase, candidate_view=draft, layout_view=request["layout_view"],
                       placement_channel_spacing_um=request["channel_spacing_um"])
        result = _skill_record(client, skill, remaining, directory, phase)
        phases[-1]["state"] = "returned"
        _write(directory / "vxl-phases.json", {"draft_view": draft, "phases": phases})
        return result

    draft_created = False
    try:
        generated = submit("submitted", _generate_placement_skill(request, draft))
        if len(generated) not in (4, 5) or generated[0] != "vxl_generated":
            raise ValueError("Missing saved VXL generation receipt")
        draft_created = True
        _, path, source_stamp, target_stamp, *inventory = generated
        if (not _layout_revision(client, path, remaining) or not isinstance(source_stamp, str) or not source_stamp.isdigit()
                or target_stamp is not None and (not isinstance(target_stamp, str) or not target_stamp.isdigit())):
            raise ValueError("VXL generation did not identify saved OA inputs")
        contract = request.get("_matching_contract")
        if contract and not (inventory and inventory[0]):
            raise ValueError("Matching contract requires an OA source inventory within the matching budget")
        if contract and request["channel_spacing_um"] == 0:
            raise ValueError("Matching contract requires a positive technology placement channel")
        if inventory and inventory[0] and request["channel_spacing_um"] > 0:
            graph, grid, source_path = inventory[0]
            source_hash = _layout_revision(client, source_path, remaining)
            if not source_hash or contract and source_hash != contract["schematic_sha256"]:
                raise ValueError("Matching contract differs from the saved schematic revision")
            plan = analog.matching_plan(_graph_devices(graph), contract, grid=float(grid))
            if plan["groups"] or plan["capacitor_arrays"] or plan["diffusion_neighbors"]:
                units = submit("vxl_units", _craft_units_skill(request, draft, plan))
                if units and units[0] == "vxl_units_error":
                    detail = units[1] if len(units) > 1 else "unknown native SKILL error"
                    raise ValueError(f"Native PCell preparation failed: {detail}")
                if len(units) != 4 or units[:2] != ["vxl_units", True]:
                    raise ValueError("Missing saved PCell preparation receipt")
                gap = max(float(units[3]), request["channel_spacing_um"])
                craft = analog.place_units(plan, units[2], float(grid), gap)
                physical = {src: sorted(row[1] for row in units[2] if row[0] == src) for src, _ in plan["gate_pins"]}
                craft["gates"] = [(physical[src][0], gate) for src, gate in plan["gate_pins"]]
                neighbors = []
                for group in plan["groups"]:
                    sources = {row[1] for row in units[2] if row[0] in group["members"]}
                    trials = [p for p in craft["neighbors"] if p[0] in sources and p[1] in sources]
                    if group["kind"] == "differential_pair" and group["members"][0] in plan["splits"]:
                        if len(trials) == len(physical[group["members"][0]]):
                            neighbors.append(trials)
                    else:
                        neighbors.extend([p] for p in trials)
                grouped = {n for group in plan["groups"] for n in group["members"]}
                ungrouped = {row[1] for row in units[2] if row[0] not in grouped}
                neighbors.extend([p] for p in craft["neighbors"] if p[0] in ungrouped and p[1] in ungrouped)
                craft["neighbors"] = neighbors
                request["_craft_units"] = craft
                request["_craft_source_revision"] = {"path": source_path, "sha256": source_hash}
        prepared = submit("vxl_prepare", _prepare_placement_skill(request, draft, source_stamp))
        # IC26.1 can omit optional pin-access fields for a compact two-transistor
        # source.  The saved flag is the hard preparation boundary.  ConnRef is
        # confirmed again by the saved binding readback below, so a missing optional
        # boolean must not be reported as a missing placement receipt.
        if (not isinstance(prepared, list) or len(prepared) < 3
                or prepared[0] != "vxl_prepared" or prepared[1] is not True):
            raise ValueError("Missing saved VXL placement and binding receipt")
        prepared_conn_ref = prepared[2] is True
        try:
            prepared_grid = next(float(value) for value in reversed(prepared[3:])
                                 if isinstance(value, (int, float)) and not isinstance(value, bool)
                                 and 0 < float(value) < 1)
        except StopIteration:
            prepared_grid = 0.005
        prepared_layers = next((value for value in reversed(prepared[3:]) if isinstance(value, list) and value),
                               list(_profile_routing_layers(_profile_for_request(request))) or ["M1"])
        readback = _skill_record(client, _binding_skill({**request, "layout_view": draft}), remaining, directory, "vxl_draft_binding")
        binding = _vxl_binding(client, remaining, readback)
        if (request.get("_craft_units") and request["_craft_units"].get("neighbors")
                and _has_collapsed_craft_overlap(binding)):
            # Native lxChain abutment collapsed/reverted after save+reopen on this PDK
            # (leaving >50% overlapping devices on disk). Re-apply clean non-overlapping
            # craftPositions with abutment disabled so matched pairs preserve channel spacing.
            request["_craft_units"] = {**request["_craft_units"], "neighbors": []}
            prepared = submit("vxl_prepare_noabut", _prepare_placement_skill(request, draft, source_stamp))
            if (not isinstance(prepared, list) or len(prepared) < 3
                    or prepared[0] != "vxl_prepared" or prepared[1] is not True):
                raise ValueError("Missing saved VXL placement and binding receipt")
            prepared_conn_ref = prepared[2] is True
            readback = _skill_record(client, _binding_skill({**request, "layout_view": draft}),
                                     remaining, directory, "vxl_draft_binding_noabut")
            binding = _vxl_binding(client, remaining, readback)
        placement_receipt = {
            "schema_version": 1,
            "action": "gen_from_source",
            "lib": request["lib"], "cell": request["cell"], "layout_view": request["layout_view"],
            "candidate_view": draft, "candidate_path": path,
            "source_stamp": source_stamp, "target_stamp": target_stamp,
            "prepared": {"saved": True, "conn_ref": prepared_conn_ref,
                          "grid_um": prepared_grid, "pin_layers": prepared_layers},
            "binding": {**binding, "_saved_path": binding["_saved_path"]},
        }
        _write(directory / "vxl-placement-binding.json", placement_receipt, durable=True)
        if (binding["_saved_path"] != path or not binding["layout_revision"] or not binding["binding_ok"]
                or _pin_failures(request, binding, prepared_grid, prepared_layers)):
            return ["ok", "gen_from_source", None], draft
        if request.get("_craft_units"):
            metrics = _matching_readback(request, binding)
            if metrics is None:
                raise ValueError("Missing saved analog placement readback")
            for group in plan["groups"]:
                if group["kind"] == "differential_pair" and group["members"][0] in plan["splits"]:
                    delta = metrics["centroid_deltas_um"].get(group["id"])
                    if delta is None or delta > float(grid) + 1e-9:
                        raise ValueError("Saved differential-pair centroid exceeds the manufacturing grid")
            request["_craft_draft_revision"] = {"path": path, "sha256": binding["layout_revision"]}
        if _layout_revision(client, path, remaining) != binding["layout_revision"]:
            raise ValueError("VXL candidate changed before publication")
        if request.get("_craft_source_revision"):
            source_now = _layout_revision(client, request["_craft_source_revision"]["path"], remaining)
            if source_now != request["_craft_source_revision"]["sha256"]:
                raise ValueError("Analog source changed before publication")
            if binding["layout_revision"] != request["_craft_draft_revision"]["sha256"]:
                raise ValueError("Prepared draft changed before publication")
        published = submit("vxl_publish", _publish_placement_skill(request, draft, source_stamp, target_stamp))
        if published != ["vxl_published", True, True]:
            raise RuntimeError("VXL publication could not confirm the saved layout and ConnRef")
        return ["ok", "gen_from_source", *prepared[1:]], draft
    except Exception:
        if draft_created and client is not None:
            try:
                _cleanup_vxl_draft(client, request, draft, directory, remaining, phase="vxl_error_cleanup")
            except Exception:
                pass
        raise


def _oa_checksum_command(revisions):
    # Pass files directly to sha256sum so Cadence IPC does not have to
    # preserve nested shell quoting in a checksum pipeline.
    command = shlex.join(["/usr/bin/timeout", "15", "/usr/bin/sha256sum", "--",
                          *(item["path"] for item in revisions)])
    expected = "".join(f"{item['sha256']}  {item['path']}\n" for item in revisions)
    return command, expected


def _locked_layout_checks(source, revision):
    command, expected = _oa_checksum_command((revision,))
    refresh = f'''
      unless(member(srcCV~>mode list("a" "w"))
        restoreSourceMode=srcCV~>mode
        unless(dbReopen(srcCV "a") error("Cannot lock approved Animate source")))
      unless(isCallable('dbRefreshCellView) && dbRefreshCellView(srcCV)
        error("Cannot refresh approved Animate source from disk"))
      srcCV=dbFindOpenCellViewByName({source})
      unless(srcCV && member(srcCV~>mode list("a" "w")) && !srcCV~>modifiedButNotSaved
        error("Approved Animate source is no longer locked and clean"))
    '''
    check = f'''
      let((srcFile child)
        srcFile=ddGetObj({source} "layout.oa")
        unless(srcFile && equal(srcFile~>readPath {q(revision["path"])}) &&
               member(srcCV~>mode list("a" "w")) && !srcCV~>modifiedButNotSaved
          error("Approved Animate source no longer matches"))
        child=ipcBeginProcess({q(command)})
        unless(child error("Cannot verify approved Animate source"))
        ipcWait(child)
        unless(ipcGetExitStatus(child)==0 && equal(ipcReadProcess(child) {q(expected)})
          error("Approved Animate source revision changed")))
    '''
    return refresh, check


def vxl_skill(request: dict[str, Any]) -> str:
    """Generate non-interactive SKILL against the specified saved views."""
    cell, sch, layout = _vxl_cells(request)
    action = request["action"]
    if action == "check_binding":
        return _binding_skill(request)
    if action == "route":
        return _route_probe_skill(request)
    if action == "export_gds":
        return _layout_export_skill(request)
    if action == "gen_from_source":
        return _generate_placement_skill(request, "edastack_vxl_" + uuid.uuid4().hex[:12])
    pin_args = _pin_arguments(request)
    if action == "place_pins":
        require_fresh_source = ""
        revision_check = ""
        if revisions := request.get("_stage_pin_revisions"):
            require_fresh_source = 'when(openSch error("Close the open schematic before stage pin placement"))'
            saved_layout, saved_source = (revisions[role] for role in ("layout_rev", "schematic_rev"))
            command, _ = _oa_checksum_command((saved_layout, saved_source))
            revision_check = f"""
            let((layFile schFile child)
              layFile=ddGetObj({layout} "layout.oa")
              schFile=ddGetObj({sch} "sch.oa")
              unless(member(layCV~>mode list("a" "w")) && !layCV~>modifiedButNotSaved &&
                     layFile && equal(layFile~>readPath {q(saved_layout['path'])}) &&
                     schFile && equal(schFile~>readPath {q(saved_source['path'])})
                error("Cannot verify locked pin placement inputs"))
              child=ipcBeginProcess({q(command)})
              unless(child error("Cannot start pin placement revision check"))
              ipcWait(child)
              unless(ipcGetExitStatus(child)==0 error("Locked pin placement checksum command failed")))
            """
        return _PIN_SKILL + f"""
        let((layCV schCV openSch saved pins)
          unless(ddGetObj({layout} "layout.oa") error("Saved target layout is unavailable"))
          when(dbFindOpenCellViewByName({layout}) error("Close the target layout before placing pins"))
          unwindProtect(progn(
            layCV=dbOpenCellViewByType({layout} "maskLayout" "a")
            unless(layCV error("Cannot edit target layout"))
            {revision_check}
            openSch=dbFindOpenCellViewByName({sch})
            {require_fresh_source}
            schCV=or(openSch dbOpenCellViewByType({sch} nil "r"))
            unless(schCV && !schCV~>modifiedButNotSaved error("A saved schematic is required"))
            {revision_check}
            pins=esVxlPlacePins(layCV schCV {pin_args} nil)
            saved=or(dbSave(layCV) t)
            list("ok" "place_pins" saved length(layCV~>terminals) car(pins) cadr(pins) caddr(pins) nth(3 pins))
          ) progn(
            when(layCV if(saved then dbClose(layCV) else dbPurge(layCV)))
            when(schCV && !openSch dbClose(schCV))))
        )
        """
    # Build and validate a separate view before publishing a new or replacement layout.
    draft_view = q("edastack_vxl_" + uuid.uuid4().hex[:12])
    draft = f"{cell} {draft_view}"
    target_view = q(request["layout_view"])
    source = f'{cell} {q(request["source_view"])}'
    source_check = ""
    refresh_source = ""
    source_mode = "r"
    if revision := request.get("_animate_source_revision"):
        source_mode = "a"
        refresh_source, source_check = _locked_layout_checks(source, revision)
    prepare = f"""
          openSrc=dbFindOpenCellViewByName({source})
          srcCV=or(openSrc dbOpenCellViewByType({source} "maskLayout" {q(source_mode)}))
          unless(srcCV && !srcCV~>modifiedButNotSaved error("Saved prototype view is unavailable"))
          {refresh_source}
          {source_check}
          layCV=dbCopyCellView(srcCV {draft} nil nil t)
          {source_check}
        """
    replacing = "" if request["replace"] else f'when(ddGetObj({layout}) error("Target layout already exists; pass replace true"))'
    return _PIN_SKILL + f"""
      let((openSch schCV openSrc srcCV restoreSourceMode layCV out saved bound pins insts terms)
        {replacing}
        when(dbFindOpenCellViewByName({layout}) error("Close the target layout before publishing"))
        openSch=dbFindOpenCellViewByName({sch})
        schCV=or(openSch dbOpenCellViewByType({sch} nil "r"))
        unwindProtect(progn(
          unless(schCV && !schCV~>modifiedButNotSaved error("A saved schematic is required"))
          {prepare}
          unless(layCV error("Candidate layout is unavailable"))
          unless(esVxlSetConnRef(layCV schCV) error("Candidate layout ConnRef did not match the saved schematic"))
          pins=esVxlPlacePins(layCV schCV {pin_args} nil)
          insts=length(layCV~>instances)
          terms=length(layCV~>terminals)
          unless(dbSave(layCV) error("Cannot save candidate layout"))
          {replacing}
          when(dbFindOpenCellViewByName({layout}) error("Target layout was opened during generation"))
          out=dbCopyCellView(layCV {cell} {target_view} nil nil {("t" if request["replace"] else "nil")})
          when(out
            bound=esVxlSetConnRef(out schCV)
            saved=dbSave(out)
          )
          list("ok" {q(action)} saved when(bound t) insts terms car(pins) cadr(pins) caddr(pins) nth(3 pins))
        ) progn(
          when(out dbClose(out))
          when(layCV dbClose(layCV))
          when(ddGetObj({draft}) ddDeleteObj(ddGetObj({draft})))
          when(srcCV && openSrc && restoreSourceMode dbReopen(srcCV restoreSourceMode))
          when(srcCV && !openSrc dbClose(srcCV))
          when(schCV && !openSch dbClose(schCV))))
      )
    """


def _binding_skill(request):
    _, sch, layout = _vxl_cells(request)
    craft_gate = _craft_graph_gate(request, "layCV", "schCV")
    return _PIN_SKILL + _INSTANCE_SKILL + _CRAFT_READ_SKILL + f"""
      let((schCV layCV openSch openLay file access)
        openSch=dbFindOpenCellViewByName({sch})
        openLay=dbFindOpenCellViewByName({layout})
        unwindProtect(progn(
          schCV=or(openSch dbOpenCellViewByType({sch} nil "r"))
          layCV=or(openLay dbOpenCellViewByType({layout} "maskLayout" "r"))
          file=ddGetObj({layout} "layout.oa")
          unless(schCV && layCV && file && !schCV~>modifiedButNotSaved && !layCV~>modifiedButNotSaved
            error("A saved schematic and layout are required for binding readback"))
          access=esVxlTermAccess(layCV)
          list("ok" "check_binding"
            mapcar(lambda((i) i~>name) setof(i schCV~>instances esVxlRealInst(i)))
            mapcar(lambda((i) i~>name) setof(i layCV~>instances esVxlRealInst(i))) schCV~>terminals~>name
            mapcar(lambda((tm) tm~>name) setof(tm layCV~>terminals exists(p tm~>pins p~>figs)))
            mapcar(lambda((s) s~>theLabel) setof(s layCV~>shapes s~>objType=="label" && cadr(s~>lpp)=="pin"))
            schCV~>nets~>name layCV~>nets~>name file~>readPath access esVxlConnRefMatches(layCV schCV)
            esVxlInventory(layCV schCV) esVxlNetBinding(layCV schCV)
            {craft_gate}
              esCraftMeasured(layCV schCV)))
        ) progn(
          when(layCV && !openLay dbClose(layCV))
          when(schCV && !openSch dbClose(schCV))))
      )
    """


_INSTANCE_SUFFIX = re.compile(r"(?:\.[0-9]+|\([0-9]+\)|<[0-9]+>|\[[0-9]+\])+\Z")


def _instance_mapping(source, layout):
    mapping = {name: [] for name in sorted(source)}
    longest_first = sorted(source, key=lambda name: (-len(name), name))
    extra = []
    for name in sorted(layout):
        plain = name.removeprefix("|")
        base = name if name in mapping else plain if plain in mapping else next(
            (item for item in longest_first if plain.startswith(item) and _INSTANCE_SUFFIX.fullmatch(plain[len(item):])),
            None,
        )
        if base is None:
            extra.append(name)
        else:
            mapping[base].append(name)
    return mapping, extra


def _device_inventory(rows):
    def count(value):
        if value is None:
            return 1
        number = float(value)
        if not math.isfinite(number) or not number.is_integer() or not 1 <= number <= 4096:
            raise ValueError("Unresolved device multiplicity")
        return int(number)

    result = {}
    for name, lib, cell, fingers, multiplier, *geometry in rows or []:
        if name in result:
            raise ValueError(f"Duplicate device inventory entry {name}")
        units = count(fingers) * count(multiplier)
        measure = ()
        if geometry and geometry[0] and all(value is not None for value in geometry[0]):
            w, length = map(float, geometry[0])
            measure = ("mos", length, w*units)
        elif len(geometry) > 1 and geometry[1] and all(value is not None for value in geometry[1]):
            length, width, copies = geometry[1]
            measure = ("mim", float(length), float(width), count(copies))
        result[name] = (lib, cell, units, *measure)
    return result


def evaluate_binding(record: list) -> dict[str, Any]:
    """Compare schematic vs layout instances, pins, pin labels, and nets returned by check_binding."""
    sch_insts = list(record[2] or [])
    lay_insts = list(record[3] or [])
    sch_terms = list(record[4] or [])
    lay_pins = list(record[5] or [])
    lay_labels = list(record[6] or [])
    sch_nets = list(record[7] or [])
    lay_nets = list(record[8] or [])

    mapping, extra = _instance_mapping(sch_insts, lay_insts)
    missing_insts = [name for name, matched in mapping.items() if not matched]
    mismatched = {}
    if len(record) >= 13:
        source_rows, layout_rows, native, mosaics = record[12]
        if {name: sorted(insts or []) for name, insts in native or []} != mapping:
            raise ValueError("OA routing and binding disagree on the source instance map")
        source, layout = _device_inventory(source_rows), _device_inventory(layout_rows)
        if source.keys() != mapping.keys() or layout.keys() != set(lay_insts):
            raise ValueError("Incomplete device master/multiplicity readback")
        for name, matched in mapping.items():
            members = [layout[inst] for inst in matched]
            expected = source[name]
            total = sum(member[2] for member in members)
            same_size = total == expected[2]
            if members and expected[3:4] == ("mos",):
                same_size = (all(m[3:5] == expected[3:5] for m in members)
                             and math.isclose(sum(m[5] for m in members if len(m)>5), expected[5], rel_tol=1e-8))
            elif members and expected[3:4] == ("mim",):
                # Native parallel units preserve aspect ratio and total plate area.
                same_size = (all(m[3:4] == ("mim",) and m[5] > 0 and
                                 math.isclose(m[4]/m[5], expected[4]/expected[5], rel_tol=.002) for m in members)
                             and math.isclose(sum(m[4]*m[5]*m[6] for m in members if len(m)>6),
                                              expected[4]*expected[5]*expected[6], rel_tol=.002))
            if matched and (any(row[:2] != expected[:2] for row in members) or not same_size):
                mismatched[name] = {"expected": expected, "matched": members}
        if mosaics is True:
            mismatched["mosaics"] = "OA mosaic terminal transforms are unsupported"
    missing_connections = list(record[13] or []) if len(record) >= 14 else []
    lay_pin_set = set(lay_pins)
    lay_label_set = set(lay_labels)
    missing_pins = sorted(t for t in sch_terms if t not in lay_pin_set)
    missing_labels = sorted(t for t in sch_terms if t not in lay_label_set)
    missing_nets = sorted(n for n in sch_nets if n not in set(lay_nets))
    binding_ok = not any((missing_insts, extra, mismatched, missing_pins, missing_labels, missing_nets,
                          missing_connections))
    return {
        "binding_ok": binding_ok,
        **({"analog_readback": record[14]} if len(record)>14 and record[14] else {}),
        "sch_instances": sch_insts,
        "lay_instances": lay_insts,
        "missing_instances": missing_insts,
        "extra_instances": extra,
        "instance_map": mapping,
        "instance_mismatches": mismatched,
        "missing_connections": missing_connections,
        "sch_terminals": sch_terms,
        "lay_pins": lay_pins,
        "lay_pin_labels": lay_labels,
        "missing_pins": missing_pins,
        "missing_pin_labels": missing_labels,
        "sch_nets": sch_nets,
        "lay_nets": lay_nets,
        "missing_nets": missing_nets,
    }

def _layout_export_skill(request):
    _, sch, layout = _vxl_cells(request)
    return _PIN_SKILL + f"""
      let((cv opened file sourceFile openSch tech)
        opened=dbFindOpenCellViewByName({layout})
        openSch=dbFindOpenCellViewByName({sch})
        cv=or(opened dbOpenCellViewByType({layout} "maskLayout" "r"))
        unwindProtect(progn(
          file=ddGetObj({layout} "layout.oa")
          sourceFile=ddGetObj({sch} "sch.oa")
          unless(cv && file && !cv~>modifiedButNotSaved && !openSch~>modifiedButNotSaved
            error("Streamout requires a saved layout and no unsaved source edits"))
          tech=techGetTechLibName(ddGetObj(cv~>libName))
          list("layout_export" file~>readPath getWorkingDir() tech esVxlTermAccess(cv)
               when(sourceFile sourceFile~>readPath))
        ) when(cv && !opened dbClose(cv)))
      )
    """


def _layout_export_config(request, technology):
    for pdk, config in load_pdk_registry().items():
        if request.get("pdk") in {None, pdk} and config["oa_tech_lib"] == technology:
            return config
    raise ValueError("Saved layout has no matching registered streamout layer map")


def _layout_export_proof(client, request, directory, remaining, *, expected_revision=None):
    record = _skill_record(client, _layout_export_skill(request), remaining, directory, "layout-export-probe")
    if len(record) != 6 or record[0] != "layout_export":
        raise ValueError("Missing saved layout export readback")
    _, path, workdir, technology, terminals, source = record
    path = _validate_remote_path(path, "saved layout path", allow_readonly=True)
    workdir = _validate_remote_path(workdir, "Virtuoso working directory", allow_readonly=True)
    revision = _layout_revision(client, path, remaining)
    if not revision or expected_revision is not None and revision != expected_revision:
        raise ValueError("Saved layout changed before export")
    source_revision = _layout_revision(client, source, remaining) if source else None
    _layout_export_config(request, technology)
    return {"lib": request["lib"], "cell": request["cell"], "view": request["layout_view"],
            "path": path, "sha256": revision, "workdir": workdir, "technology": technology,
            "terminals": _pin_access(terminals), "source_path": source, "source_sha256": source_revision}


def _streamout_command(proof, config, seconds):
    cds_lib = posixpath.join(_validate_remote_path(proof["workdir"], "Virtuoso working directory",
                                                  allow_readonly=True), "cds.lib")
    layout = _validate_remote_path(proof["path"], "saved layout path", allow_readonly=True)
    layermap = config["layermap"]
    fields = {"-library": proof["lib"], "-topCell": proof["cell"], "-view": proof["view"],
              "-strmFile": "layout.gds", "-layerMap": layermap, "-logFile": "strmout.log"}
    for flag, value in fields.items():
        if not isinstance(value, str) or not value.isprintable() or value.startswith("-"):
            raise ValueError(f"Invalid strmout argument for {flag}")
    stream = ("env", "-u", "DISPLAY", "-u", "WAYLAND_DISPLAY", "-u", "XAUTHORITY", "LC_ALL=C",
              "strmout", *(part for pair in fields.items() for part in pair))
    checks = [(proof["sha256"], layout)]
    if proof["source_sha256"]:
        source = _validate_remote_path(proof["source_path"], "saved schematic path", allow_readonly=True)
        checks.append((proof["source_sha256"], source))
    if any(not re.fullmatch(r"[0-9a-f]{64}", sha) or "\\" in path for sha, path in checks):
        raise ValueError("Invalid OA identity for strmout")
    check = "printf '%s\\n' " + shlex.join([f"{sha}  {path}" for sha, path in checks])
    hash_oa = shlex.join(("/usr/bin/sha256sum", "--", *(path for _, path in checks)))
    command = shlex.join(("/usr/bin/timeout", "--kill-after=5s", f"{seconds:.3f}s", *stream))
    return "\n".join((
        "set -eu", "umask 077",
        f"test -s {shlex.quote(cds_lib)}", f"test -s {shlex.quote(layermap)}",
        f"ln -s -- {shlex.quote(cds_lib)} cds.lib",
        f"{check} > oa.expected", f"{hash_oa} > oa.before", "cmp -s oa.expected oa.before",
        f"/usr/bin/sha256sum -- {shlex.quote(layermap)} > layermap.before",
        f"{command} > strmout.stdout 2>&1",
        "/usr/bin/sha256sum --check --status layermap.before",
        f"{hash_oa} > oa.after", "cmp -s oa.before oa.after",
        "test -s layout.gds && test -s strmout.log",
        'test "$(/usr/bin/stat -c %s -- layout.gds)" -le 75497472',
        'test "$(/usr/bin/stat -c %s -- strmout.log)" -le 16777216',
        "/usr/bin/sha256sum -- layout.gds strmout.log > streamout.sha256",
    ))


_STREAMOUT_FILES = ("layout.gds", "strmout.log", "strmout.stdout", "oa.before", "oa.after", "layermap.before", "streamout.sha256")


def _verified_streamout(proof, config, root):
    from .virtuoso_adapter import _gds_structure

    def digest(path):
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    before, after = (root / "oa.before").read_text(), (root / "oa.after").read_text()
    expected = f'{proof["sha256"]}  {proof["path"]}\n'
    if proof["source_sha256"]:
        expected += f'{proof["source_sha256"]}  {proof["source_path"]}\n'
    if before != expected or after != expected:
        raise ValueError("Layout or source OA revision changed during export")
    layermap = re.fullmatch(r"([0-9a-f]{64})  (.+)\n", (root / "layermap.before").read_text())
    if not layermap or layermap[2] != config["layermap"]:
        raise ValueError("Streamout layer map identity did not match the PDK registry")
    ports = {}
    for terminal in proof["terminals"]:
        name = terminal["name"]
        ports[name] = {tuple(config["pin_layers"]["/".join(label["lpp"])])
                       for label in terminal["labels"] if "/".join(label["lpp"]) in config["pin_layers"]}
    gds, log = root / "layout.gds", root / "strmout.log"
    for path, limit in ((gds, 72), (log, 16)):
        if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= limit * 1024 * 1024:
            raise ValueError(f"Missing or oversized {path.name}")
    log_text = log.read_text(errors="replace")
    current_run = product_start = 0
    first_product = len(log_text)
    for start in re.finditer(r"(?im)^(?:(?P<product>[ \t]*Product[ \t]*:[ \t]*Virtuoso\(R\)[ \t]+XStream[ \t]+Out)"
                             r"|[ \t]*Started[ \t]+at[ \t]*:)", log_text):
        current_run = start.start()
        if start["product"]:
            product_start = current_run
            first_product = min(first_product, product_start)
    # Check the startup prefix and the latest product section for errors.
    run_log = log_text[current_run:]
    completion = re.compile(r"(?m)^[ \t]*(?:INFO(?:[ \t]*\([ \t]*XSTRM-234[ \t]*\))?|XSTRM-234)[ \t]*:[ \t]*"
                            r"Translation completed\.([^\r\n]*)")
    completion_counts = re.compile(
        r"""[ \t]*(?P<quote>['"]?)(?P<errors>\d+)(?P=quote)[ \t]+error\(s\)[ \t]+and[ \t]+"""
        r"""(?P<wquote>['"]?)\d+(?P=wquote)[ \t]+warning\(s\) found\.[ \t]*""")
    completed = [(row.start(), completion_counts.fullmatch(row[1])) for row in completion.finditer(log_text)
                 if row.start() < first_product or row.start() >= product_start]
    if (not any(position >= current_run for position, _ in completed)
            or any((counts is None and position >= current_run) or (counts is not None and counts["errors"] != "0")
                   for position, counts in completed)
            or re.search(r"(?im)^[ \t]*(?:\*?(?:ERROR|FATAL))(?:\W|$)|\b(?:XSTRM-273|Translation failed|OPEN_FAILED)\b",
                         log_text)):
        raise ValueError("strmout log does not prove a successful XStream translation")
    cell = proof["cell"]
    cellview = re.escape(f"{proof['lib']}/{cell}/{proof['view']}")
    translated = re.findall(rf"(?m)\bTranslating\s+cellview\s+{cellview}\s+as\s+STRUCTURE\s+(\S+?)\.[ \t]*$",
                            run_log)
    if set(translated) != {cell}:
        raise ValueError("strmout log does not identify the requested top cellview and structure")
    verified = _gds_structure(gds, cell, ports, structure_names=True)
    gds_sha256, log_sha256 = digest(gds), digest(log)
    if (root / "streamout.sha256").read_text() != f"{gds_sha256}  layout.gds\n{log_sha256}  strmout.log\n":
        raise ValueError("Collected streamout files differ from their native SHA-256 receipts")
    return {"top_cell": cell, "structures": verified["structures"], "port_labels": tuple(sorted(ports)),
            "layers": tuple(sorted({layer for layer, _purpose in verified["geometry_layers"]})),
            "layout_revision": proof["sha256"], "layermap_sha256": layermap[1],
            "gds_sha256": gds_sha256}


def _stage_streamout_helper(settings, action, proof, config, value):
    """Build or verify a streamout using the configured bridge environment."""
    try:
        if action == "build":
            return _streamout_command(proof, config, value)
        return _verified_streamout(proof, config, Path(value))
    except ImportError:
        # The service may be installed separately from the external Virtuoso bridge.
        pass
    python = (
        settings.resolved_bridge_python()
        if hasattr(settings, "resolved_bridge_python")
        else Path(getattr(settings, "bridge_python", None) or sys.executable)
    )
    bridge = (
        settings.resolved_bridge_src()
        if hasattr(settings, "resolved_bridge_src")
        else (Path(settings.bridge_src) if getattr(settings, "bridge_src", None) else None)
    )
    if bridge is None or not python.is_file() or not bridge.is_dir():
        raise ValueError("Configured Virtuoso bridge runtime cannot verify native streamout")
    cwd = getattr(settings, "bridge_root", None) or bridge.parent
    program = """
import json
from pathlib import Path
import sys
from edastack.virtuoso_vxl_pv import _streamout_command, _verified_streamout

action, proof, config, value = json.load(sys.stdin)
result = (_streamout_command(proof, config, value) if action == "build"
          else _verified_streamout(proof, config, Path(value)))
print(json.dumps(result, allow_nan=False))
"""
    source = Path(__file__).resolve().parents[1]
    completed = subprocess.run([str(python), "-B", "-c", program], capture_output=True, text=True,
                               input=json.dumps([action, proof, config, value]), cwd=cwd, timeout=45,
                               env={**os.environ, "PYTHONPATH": os.pathsep.join([str(source), str(bridge)])})
    if completed.returncode:
        detail = completed.stderr.strip().splitlines()
        raise ValueError("Native streamout helper failed" + (f": {detail[-1][:250]}" if detail else ""))
    return json.loads(completed.stdout)


def _extract_response_fields(response):
    try:
        from virtuoso_bridge.virtuoso.response import response_fields
        return response_fields(response)
    except ModuleNotFoundError:
        payload = response.model_dump(mode="json") if hasattr(response, "model_dump") else (
            response if isinstance(response, dict) else {}
        )
        errors = payload.get("errors") or []
        status = payload.get("status")
        data = payload.get("data")
        return errors, status, data


def export_layout_gds(client, request, directory, remaining, *, mark_submitted=lambda **_identity: None):
    """Headless standalone streamout on the host owning the saved OA view."""
    proof = _layout_export_proof(client, request, directory, remaining)
    config = _layout_export_config(request, proof["technology"])
    root = directory / "streamout"
    root.mkdir(mode=0o700)
    runner = getattr(client, "ssh_runner", None)
    remote = None
    if runner is not None:
        rc, output, error = _run_remote(runner, "mktemp -d /tmp/edastack-strmout.XXXXXXXX", min(15, remaining()))
        remote = output.strip()
        if rc != 0 or not re.fullmatch(r"/tmp/edastack-strmout\.[A-Za-z0-9]{8}", remote):
            raise ValueError(f"Cannot create an isolated streamout directory: {error.strip()}")
    budget = min(120, remaining())
    if budget <= 7:
        raise TimeoutError("Streamout time budget is exhausted")
    script = _streamout_command(proof, config, budget - 6)
    command = ("/bin/bash", "-c", script)
    mark_submitted(layout_view=request["layout_view"], before_revision=proof["sha256"],
                   vxl_phase="export_gds", remote_run_dir=remote)
    if runner is None:
        completed = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=budget, check=False)
        rc, error = completed.returncode, completed.stderr
    else:
        rc, _, error = _run_remote(runner, f"cd {shlex.quote(remote)} && {shlex.join(command)}", budget)
    if rc != 0:
        return {"execution_status": "failed", "verification_status": "not_evaluated",
                "summary": f"Headless strmout ended with exit status {rc}.",
                "data": {"remote_run_dir": remote, "stderr": error.strip()[:500]}}
    if remote:
        for name in _STREAMOUT_FILES:
            if name == "strmout.stdout":
                continue  # strmout.log is the required native diagnostic.
            errors, status, _ = _extract_response_fields(client.download_file(f"{remote}/{name}", root / name,
                                                                               timeout=remaining()))
            if status != "success" or errors:
                raise ValueError(f"Streamout collection failed for {name}")
    verified = _verified_streamout(proof, config, root)
    evidence = root / "streamout.json"
    evidence.write_text(json.dumps(verified, indent=2) + "\n")
    return {"execution_status": "succeeded", "verification_status": "passed",
            "summary": f"Headless strmout exported the saved layout {request['cell']}.",
            "data": {**verified, "gds_path": str(root / "layout.gds"), "remote_run_dir": remote},
            "artifacts": [{"path": str(root / "layout.gds"), "kind": "gds"},
                          {"path": str(root / "strmout.log"), "kind": "strmout_log"},
                          {"path": str(evidence), "kind": "streamout_readback"}]}


def publish_stage_layout(ctx, args, directory, proof):
    """Publish native layout and GDS receipts for the server-authorized layout stage."""
    from .eda import RemoteJob, run_with_native_limits
    from .native_contracts import artifact_ref, canonical_hash, emit_stage_receipt, publish_json, read_json_artifact, validate
    from .pex_dspf import PEX_DEFS

    refs = ctx.stage_inputs or {}
    if not {"schematic_rev", "pin_contract"} <= refs.keys():
        raise ValueError("Layout streamout requires the frozen schematic and pin contract")
    request = validate_vxl({**args, "action": "check_binding"})
    proof_path = directory / "vxl-stage/stage-oa.json"
    if canonical_hash(json.loads(proof_path.read_bytes())) != canonical_hash(proof):
        raise ValueError("Export proof differs from the sealed OA readback")
    if (proof["lib"], proof["cell"], proof["view"]) != (request["lib"], request["cell"], request["layout_view"]):
        raise ValueError("Streamout proof is for a different layout view")
    schematic = read_json_artifact(ctx, refs["schematic_rev"])
    design = validate("common", "DesignRev", schematic.get("design", schematic))
    pins = validate("pex", "PinContract", read_json_artifact(ctx, refs["pin_contract"]), pex=PEX_DEFS)
    config = _layout_export_config(request, proof["technology"])
    if (design["revision_sha256"] != proof["source_sha256"]
            or (design["lib"], design["cell"], design["view"]) != (proof["lib"], proof["cell"], request["sch_view"])
            or design["pdk"] != config["pdk_id"] or design["stack"] != config["default_metal_stack"]
            or pins["design"] != design or pins["cdl_primary"] != proof["cell"]
            or sorted(pins["ordered_pins"]) != sorted(term["name"] for term in proof["terminals"])):
        raise ValueError("Saved layout does not match the frozen schematic interface or PDK stack")
    layout = {**design, "view": proof["view"], "revision_sha256": proof["sha256"]}
    job = RemoteJob(ctx, "layout-streamout")
    command = _stage_streamout_helper(ctx.settings, "build", proof, config, 110)
    state = run_with_native_limits(job, {}, ["/bin/bash", "-c", command],
                                   timeout=120, collect=tuple(f"run/{name}" for name in _STREAMOUT_FILES),
                                   cadence_mps=True)
    if not state.get("termination_verified"):
        raise RuntimeError("Original strmout export requires reconciliation")
    if state.get("state") != "completed" or state.get("returncode") != 0 or state.get("collection_error"):
        raise ValueError("Native strmout did not verify the saved layout revision")
    root = job.local / "evidence/run"
    verified = _stage_streamout_helper(ctx.settings, "verify", proof, config, str(root))
    gds = artifact_ref(ctx, root / "layout.gds", "gds")
    if gds["sha256"] != verified["gds_sha256"]:
        raise ValueError("Streamed GDS changed before artifact publication")
    log = artifact_ref(ctx, root / "strmout.log", "strmout_log")
    readback = artifact_ref(ctx, proof_path, "layout_readback")
    output = publish_json(ctx, "layout-revision.json", "layout_rev",
                          {"layout": layout, "gds": gds, "schematic": design, "streamout": verified})
    return emit_stage_receipt("layout", args, "completed", [ctx.job_id],
                              [readback, log, gds], {"layout_rev": output, "gds": gds})


def _vxl_binding(client, remaining, record):
    if record[:2] != ["ok", "check_binding"] or len(record) not in {12, 14, 15}:
        raise ValueError("Saved layout has no complete OA binding readback")
    binding = evaluate_binding(record)
    binding["conn_ref_ok"] = record[11] is True
    binding["binding_ok"] &= binding["conn_ref_ok"]
    binding["_saved_path"] = record[9]
    binding["layout_revision"] = _layout_revision(client, record[9], remaining)
    binding["terminal_access"] = _pin_access(record[10])
    return binding


def _stage_layout_readback(client, request, directory, remaining):
    from .virtuoso_adapter import _write

    record = _skill_record(client, _binding_skill(request), remaining, directory, "vxl")
    binding = _vxl_binding(client, remaining, record)
    if not binding["binding_ok"] or not binding["layout_revision"]:
        raise ValueError("Layout streamout requires complete saved source binding")
    expected = request.get("_stage_expected_layout_rev", binding["layout_revision"])
    if expected != binding["layout_revision"]:
        raise ValueError("Saved layout differs from the stage binding revision")
    proof = _layout_export_proof(client, request, directory, remaining, expected_revision=expected)
    proof_path = directory / "vxl-stage/stage-oa.json"
    proof_path.parent.mkdir(mode=0o700, exist_ok=True)
    _write(proof_path, proof)
    if binding.get("analog_readback") or not request.get("_allow_unmeasured_matching"):
        matching = _matching_readback(request, binding)
    else:
        matching = None
    route = route_summary(revision=expected, binding=binding["binding_ok"], matching_metrics=matching)
    data = {"layout_revision": expected, "stage_layout": proof, "route_summary": route}
    return {"execution_status": "succeeded", "verification_status": "passed",
            "summary": "The saved layout and source binding are ready for headless streamout.",
            "data": data}


def perform_vxl(client, request: dict[str, Any], directory, remaining, *, mark_submitted=lambda **_identity: None) -> dict[str, Any]:
    action = request["action"]
    draft = None
    if action == "gen_from_source":
        record, draft = _generate_placement(client, request, directory, remaining, mark_submitted)
    else:
        skill = vxl_skill(request)
        (directory / "submitted.il").write_text(skill, encoding="ascii")
        if action == "export_gds":
            if request.get("_managed_stage"):
                return _stage_layout_readback(client, request, directory, remaining)
            return export_layout_gds(client, request, directory, remaining, mark_submitted=mark_submitted)
        if action not in {"check_binding", "route"}:
            mark_submitted(layout_view=request["layout_view"])
        record = _skill_record(client, skill, remaining, directory, "vxl")
    if action == "route":
        if len(record) != 4 or record[0] != "route_probe":
            raise ValueError("Missing native routing capability probe")
        readback = _skill_record(client, _binding_skill(request), remaining, directory, "route_binding")
        binding = _vxl_binding(client, remaining, readback)
        if record[3] is not True:
            binding.pop("_saved_path")
            analysis = {"routed": set(), "missing": dict.fromkeys(binding["sch_nets"], 0),
                        "shorts": set(), "ambiguous": set()}
            return _route_result(directory, binding, None, analysis, "unsupported",
                                 reason="The target OA technology has no registered routing layers.")
        try:
            return _perform_route(client, request, directory, remaining, record, binding, mark_submitted)
        except ValueError as exc:
            data = {"reason": str(exc), "route_summary": route_summary("unsupported")}
            return {"execution_status": "failed", "verification_status": "not_evaluated",
                    "summary": f"VXL route evidence unavailable. {exc}", "data": data}
    if record[:2] != ["ok", action] or action != "check_binding" and record[2] is not True:
        if draft and client is not None:
            try:
                _cleanup_vxl_draft(client, request, draft, directory, remaining, phase="vxl_error_cleanup")
            except Exception:
                pass
        return {"execution_status": "failed", "verification_status": "not_evaluated",
                "summary": f"VXL {action} did not confirm a saved layout.",
                "data": {"candidate_view": draft, "route_summary": route_summary()}}
    readback = (record if action == "check_binding" else
                _skill_record(client, _binding_skill(request), remaining, directory, "saved_layout_readback"))
    binding = _vxl_binding(client, remaining, readback)
    binding.pop("_saved_path")
    summary = route_summary(revision=binding["layout_revision"],
                            binding=binding["binding_ok"] and not binding["missing_nets"],
                            unrouted=binding["sch_nets"])
    if (action == "check_binding" and request.get("_matching_contract")
            and not binding.get("analog_readback")
            and not request.get("_allow_unmeasured_matching")):
        _matching_readback(request, binding)
    if binding.get("analog_readback") and (craft := _matching_readback(request, binding)):
        summary["matching_metrics"] = craft
    if action == "check_binding":
        fields = ("missing_instances", "extra_instances", "instance_mismatches", "missing_connections", "missing_pins",
                  "missing_pin_labels", "missing_nets")
        return {
            "execution_status": "succeeded",
            "verification_status": "passed" if binding["binding_ok"] else "failed",
            "metrics": {field: len(binding[field]) for field in fields},
            "artifacts": [{"path": str(directory / "vxl.json"), "kind": "vxl_readback"}],
            "errors": ([f"{field.replace('_', ' ').capitalize()}: {', '.join(map(str, binding[field]))}"
                        for field in fields if binding[field]]
                       + ([] if binding["conn_ref_ok"] else ["Saved layout ConnRef does not identify the schematic"])),
            "summary": f"VXL binding {'matched' if binding['binding_ok'] else 'is incomplete'} for the saved layout.",
            "data": {**binding, "route_summary": summary},
        }
    if action == "place_pins":
        term_count, pins_added, labels_added, grid, layers = record[3:]
    else:
        bound, inst_count, term_count, pins_added, labels_added, grid, layers = record[3:]
        if bound is not True:
            summary["binding_ok"] = False
    grid = float(grid)
    if not math.isfinite(grid) or grid <= 0 or not isinstance(layers, list) or not layers:
        raise ValueError("Missing PDK manufacturing grid or pin layer readback")
    failures = _pin_failures(request, binding, grid, layers)
    passed = not failures and (action == "place_pins" or summary["binding_ok"])
    data = {"action": action, "lib": request["lib"], "cell": request["cell"], "layout_view": request["layout_view"],
            "saved": True, "terminals": int(term_count), "pins_created": int(pins_added),
            "pin_labels_created": int(labels_added), "manufacturing_grid_um": grid, "pin_layers": layers,
            "terminal_access": binding["terminal_access"], "invalid_pin_access": failures, "oa_readback": binding,
            "route_summary": summary}
    if action != "place_pins":
        data["instances"] = int(inst_count)
        data["conn_ref_ok"] = bound is True and binding["conn_ref_ok"]
    if draft:
        if passed:
            cleaned = _cleanup_vxl_draft(client, request, draft, directory, remaining,
                                         mark_submitted=mark_submitted, phase="vxl_cleanup")
            if not cleaned:
                data["candidate_view_retained"] = draft
        elif client is not None:
            try:
                if not _cleanup_vxl_draft(client, request, draft, directory, remaining, phase="vxl_error_cleanup"):
                    data["candidate_view_retained"] = draft
            except Exception:
                data["candidate_view_retained"] = draft
    verification = "partial" if action == "gen_from_source" else "passed"
    return {"execution_status": "succeeded", "verification_status": verification if passed else "failed",
            "summary": f"VXL {action} saved and reopened the layout. Created {pins_added} pins and {labels_added} labels."
                       + (" Routing has not run." if action == "gen_from_source" else "")
                       + (" Saved ConnRef could not be confirmed." if data.get("conn_ref_ok") is False else "")
                       + (f" Unconfirmed pin access: {', '.join(failures)}." if failures else ""),
            "data": data}


# Route helpers live in layout_router. These lazy proxies keep direct imports of
# layout_vxl usable without creating an import cycle. The facade synchronizes
# monkeypatched collaborators before invoking a worker function.
def _router_proxy(name):
    def call(*args, **kwargs):
        from . import layout_router
        return getattr(layout_router, name)(*args, **kwargs)
    call.__name__ = name
    return call

for _name in (
    "_layout_revision", "_pin_access", "_pin_failures", "route_summary", "_route_probe_skill", "_route_snapshot_skill",
    "_matching_readback", "_perform_route", "_route_result",
    "_read_route_snapshot", "_route_connectivity", "_route_candidate_skill",
    "_publish_route", "_route_rules", "_route_targets", "_run_remote",
):
    globals().setdefault(_name, _router_proxy(_name))
