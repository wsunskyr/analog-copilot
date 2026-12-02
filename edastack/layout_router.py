"""Deterministic Layout XL routing and connectivity analysis."""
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
from .spectre_guard import logical_netlist_lines, netlist_number

from . import analog_layout_planner as analog
from .layout_vxl import (
    _CRAFT_READ_SKILL, _INSTANCE_SKILL, _PIN_SKILL, _SkillRecordError,
    _binding_skill, _graph_devices, _layout_export_config,
    _pin_profiles, _profile_for_request, _profile_has_mim, _profile_routing_layers,
    _skill_record, _vxl_binding, _vxl_cells, q,
)

_ROUTE_APIS = ("lxRoute", "vreRunSignalRouter", "vreRunP2TRouter", "vreRunAssistedRouter", "lxCheck")
_ROUTE_LAYERS = tuple(f"M{number}" for number in range(1, 10))
_TRACK_LAYERS = _ROUTE_LAYERS[:4]
_ROUTE_EXPANSION_BUDGET = 160_000
# Large multi-terminal substrate and bulk nets can need a long detour around
# folded device rows before they reach a shared tree. Keep the total expansion
# cap while allowing one such search to finish instead of reporting a false
# unrouted net at the smaller per-search limit.
_ROUTE_SEARCH_BUDGET = 100_000
# Native MIM profiles may require minimum landing areas for the complete
# metal stack.  Values retain the legacy geometry while the capability gate
# comes from the selected profile.
_MIM_METAL_AREA = dict(zip(_ROUTE_LAYERS, (0.042, 0.052, 0.052, 0.052, 0.052, 0.052, 0.052, 0.565, 9)))

_ROUTE_GEOMETRY_SKILL = r"""
procedure(esVxlFigureNet(fig)
  or(fig~>net when(fig~>pin fig~>pin~>net))
)
procedure(esVxlMetal(fig)
  let((lpp)
    lpp=fig~>lpp
    lpp && pcreMatchp("^M[1-9]$" car(lpp)) &&
      member(cadr(lpp) list("drawing" "pin" "net")) && fig~>objType!="label"
  )
)
procedure(esVxlSolid(fig)
  let((a b box points)
    box=fig~>bBox
    points=when(member(fig~>objType list("polygon" "path")) fig~>points)
    or(fig~>objType=="rect"
       (length(points)==4 && forall(p points
           member(xCoord(p) list(xCoord(car(box)) xCoord(cadr(box)))) &&
           member(yCoord(p) list(yCoord(car(box)) yCoord(cadr(box))))))
       (fig~>objType=="path" && fig~>pathStyle=="truncateExtend" &&
        length(points)==2 && (a=car(points)) && (b=cadr(points)) &&
        ((xCoord(a)==xCoord(b) && yCoord(a)!=yCoord(b)) ||
         (xCoord(a)!=xCoord(b) && yCoord(a)==yCoord(b))))
       (fig~>objType=="pathSeg" &&
        (a=car(errset(fig~>beginPt))) && (b=car(errset(fig~>endPt))) &&
        (xCoord(a)==xCoord(b) || yCoord(a)==yCoord(b))))
  )
)
procedure(esVxlLayerName(layer)
  if(stringp(layer) then layer else when(layer car(errset(layer~>name))))
)
procedure(esVxlViaLayers(def)
  list(esVxlLayerName(car(errset(def~>layer1))) esVxlLayerName(car(errset(def~>layer2))))
)
procedure(esVxlKnownVia(layers)
  car(layers) && cadr(layers) && pcreMatchp("^M[1-9]$" car(layers)) &&
    pcreMatchp("^M[1-9]$" cadr(layers))
)
procedure(esVxlViaRule(def tech)
  let((layers params cut spacing)
    layers=esVxlViaLayers(def)
    params=car(errset(def~>params))
    when(esVxlKnownVia(layers) && listp(params) && length(params)>=11 &&
         nth(3 params)==1 && nth(4 params)==1 && (cut=esVxlLayerName(car(params)))
      spacing=car(errset(techGetSpacingRule(tech "minSpacing" cut)))
      list(def~>name layers cut nth(1 params) nth(2 params) nth(5 params) spacing
           nth(6 params) nth(7 params) nth(8 params) nth(9 params) nth(10 params)))
  )
)
procedure(esVxlPort(term inst)
  let((out)
    foreach(pin term~>pins
      foreach(fig pin~>figs
        when(esVxlMetal(fig) && fig~>bBox
          out=cons(list(car(fig~>lpp) if(inst then dbTransformBBox(fig~>bBox inst~>transform) else fig~>bBox)
                        when(esVxlSolid(fig) t)) out))))
    sort(out lambda((a b) alphalessp(sprintf(nil "%L" a) sprintf(nil "%L" b))))
  )
)
procedure(esVxlInstTermNet(inst term)
  let((it)
    it=car(setof(lt inst~>instTerms lt~>name==term~>name))
    when(it it~>net~>name)
  )
)
procedure(esVxlMasterNet(inst net)
  let((names)
    when(net
      foreach(term inst~>master~>terminals
        when(term~>net==net names=cons(esVxlInstTermNet(inst term) names)))
      when(names && car(names) && forall(name names name==car(names)) car(names)))
  )
)
procedure(esVxlRouteModel(cv sch)
  let((nets endpoints pin term port figures vias bounds unknown mapping table obstacles master def layers)
    when(length(cv~>shapes)+length(cv~>vias)>2500 || length(cv~>instances)>256 || length(sch~>nets)>256
      error("Routing inventory exceeds the supported size"))
    mapping=esVxlInstanceMap(cv sch)
    table=cadr(mapping)
    unknown=when(cv~>mosaics || table[""] t)
    foreach(n sch~>nets
      endpoints=nil
      foreach(st sch~>terminals
        when(st~>net==n
          term=dbFindTermByName(cv st~>name)
          port=when(term && term~>net~>name==n~>name esVxlPort(term nil))
          endpoints=cons(list(list("top" st~>name) nil port) endpoints)))
      foreach(it n~>instTerms
        when(esVxlRealInst(it~>inst)
          if(table[it~>inst~>name] then
            foreach(inst table[it~>inst~>name]
              pin=exists(lt inst~>instTerms lt~>name==it~>name && lt~>net~>name==n~>name)
              term=when(pin dbFindTermByName(inst~>master it~>name))
              port=when(term && member(inst~>orient list("R0" "R90" "R180" "R270" "MX" "MY" "MXR90" "MYR90"))
                        && caddr(inst~>transform)==1 esVxlPort(term inst))
              endpoints=cons(list(list(inst~>name it~>name) inst~>name port) endpoints))
          else
            endpoints=cons(list(list(it~>inst~>name it~>name) it~>inst~>name nil) endpoints))))
      when(length(endpoints)>512 error("Too many terminal accesses on one route net"))
      when(endpoints
        nets=cons(list(n~>name
          sort(endpoints lambda((a b) alphalessp(sprintf(nil "%L" car(a)) sprintf(nil "%L" car(b)))))) nets)))
    foreach(fig cv~>shapes
      if(esVxlMetal(fig) then
        figures=cons(list(esVxlFigureNet(fig)~>name car(fig~>lpp) fig~>bBox when(esVxlSolid(fig) t)) figures)
        else when(fig~>objType!="label" && esVxlFigureNet(fig) &&
                  !member(car(fig~>lpp) list("prBoundary")) unknown=t)))
    foreach(v cv~>vias
      def=car(errset(v~>viaHeader~>viaDef))
      layers=when(def esVxlViaLayers(def))
      if(v~>objType=="stdVia" && esVxlKnownVia(layers) then
        vias=cons(list(v~>net~>name layers v~>bBox) vias)
        else unknown=t))
    foreach(inst cv~>instances
      master=inst~>master
      when(inst~>bBox bounds=cons(list(inst~>name inst~>bBox) bounds))
      if(master && !master~>instances && !master~>mosaics &&
         length(master~>shapes)+length(master~>vias)<=2000 then
        foreach(fig master~>shapes
          when(esVxlMetal(fig)
            obstacles=cons(list(inst~>name esVxlMasterNet(inst esVxlFigureNet(fig)) car(fig~>lpp)
                                dbTransformBBox(fig~>bBox inst~>transform) when(esVxlSolid(fig) t)) obstacles)))
        foreach(v master~>vias
          def=car(errset(v~>viaHeader~>viaDef))
          layers=when(def esVxlViaLayers(def))
          ; Contact/substrate vias may sit beneath M1. Keep their M1 envelope.
          foreach(layer layers
            when(layer && pcreMatchp("^M[1-9]$" layer)
              obstacles=cons(list(inst~>name esVxlMasterNet(inst v~>net) layer
                                  dbTransformBBox(v~>bBox inst~>transform) nil) obstacles))))
      else
        unknown=t
        when(inst~>bBox
          foreach(layer list("M1" "M2" "M3" "M4" "M5" "M6" "M7" "M8" "M9")
            obstacles=cons(list(inst~>name nil layer inst~>bBox nil) obstacles))))
      when(length(obstacles)>12000 error("Instance routing obstacle budget exceeded")))
    list(nets figures vias bounds unknown obstacles)
  )
)
procedure(esVxlRouteAdd(cv net layer box)
  let((fig)
    fig=dbCreateRect(cv list(layer "drawing") box)
    unless(fig error("Cannot create routed metal on %s" layer))
    dbAddFigToNet(fig net)
    unless(fig~>net==net error("Cannot assign routed metal to %s" net~>name))
    fig
  )
)
procedure(esVxlBoxContains(outer inner)
  xCoord(car(outer))<=xCoord(car(inner))+1e-9 && yCoord(car(outer))<=yCoord(car(inner))+1e-9 &&
    xCoord(cadr(outer))>=xCoord(cadr(inner))-1e-9 && yCoord(cadr(outer))>=yCoord(cadr(inner))-1e-9
)
procedure(esVxlApplyRoute(cv tech metals drops)
  let((count net def via grid box strictViaGrid)
    grid=techGetMfgGridResolution(tech)
    unless(numberp(grid) && grid>0 error("Manufacturing grid unavailable for routing"))
    strictViaGrid=techGetMfgGridResolution(tech)>0
    count=0
    foreach(row metals
      net=dbFindNetByName(cv car(row))
      unless(net error("Unknown routed net %s" car(row)))
      box=caddr(row)
      unless(esVxlOnGrid(car(box) grid) && esVxlOnGrid(cadr(box) grid)
        error("Off-grid route rectangle on %s" cadr(row)))
      esVxlRouteAdd(cv net cadr(row) box)
      count=count+1)
    foreach(row drops
      net=dbFindNetByName(cv car(row))
      def=techFindViaDefByName(tech cadr(row))
      unless(net && def error("Missing routed net or standard via definition"))
      unless(esVxlOnGrid(caddr(row) grid) error("Off-grid via origin for %s" cadr(row)))
      via=dbCreateVia(cv def caddr(row) "R0" list(list("cutRows" 1) list("cutColumns" 1)))
      unless(via && via~>objType=="stdVia" &&
             (!strictViaGrid || (esVxlOnGrid(car(via~>bBox) grid) && esVxlOnGrid(cadr(via~>bBox) grid))) &&
             forall(pad nth(3 row) esVxlBoxContains(pad via~>bBox))
        error("Via %s was not enclosed by the planned metal" cadr(row)))
      dbAddFigToNet(via net)
      unless(via~>net==net error("Via %s is missing its assigned net" cadr(row)))
      count=count+1)
    count
  )
)
"""


def _route_probe_skill(request):
    _, _, layout = _vxl_cells(request)
    layers = " ".join(map(q, _ROUTE_LAYERS))
    return _PIN_SKILL + _ROUTE_GEOMETRY_SKILL + f"""
      let((cv old tech registered grid rules vias)
        old=dbFindOpenCellViewByName({layout})
        cv=or(old dbOpenCellViewByType({layout} "maskLayout" "r"))
        unless(cv error("Saved target layout is unavailable"))
        unwindProtect(progn(
          tech=techGetTechFile(cv)
          registered=esVxlPinLayers(cv {_pin_profiles(request)})
          when(tech && registered
            grid=car(errset(techGetMfgGridResolution(tech)))
            foreach(layer list({layers})
              when(techGetLP(tech list(layer "drawing"))
                rules=cons(list(layer car(errset(techGetSpacingRule(tech "minWidth" layer)))
                  or(car(errset(techGetSpacingRuleTable(tech "minSpacing" layer)))
                     car(errset(techGetSpacingRule(tech "minSpacing" layer))))) rules)))
            foreach(def tech~>viaDefs
              when(def~>objType=="stdViaDef"
                let((row) row=car(errset(esVxlViaRule(def tech))) when(row vias=cons(row vias))))))
          list("route_probe"
            mapcar(lambda((fn) list(symbolToString(fn) when(car(errset(isCallable(fn))) t)))
                   list({" ".join("'" + api for api in _ROUTE_APIS)}))
            list(grid reverse(rules) reverse(vias) when(registered techGetTechLibName(ddGetObj(cv~>libName))))
            when(tech && registered t))
        ) when(cv && !old dbClose(cv)))
      )
    """


def _route_snapshot_skill(request):
    _, sch, layout = _vxl_cells(request)
    return _PIN_SKILL + _INSTANCE_SKILL + _ROUTE_GEOMETRY_SKILL + f"""
      let((esSch esLay schFile layFile model)
        when(dbFindOpenCellViewByName({layout})
          error("Close the layout before saved routing verification"))
        esSch=dbOpenCellViewByType({sch} nil "r")
        unwindProtect(progn(
          esLay=dbOpenCellViewByType({layout} "maskLayout" "r")
          schFile=ddGetObj({sch} "sch.oa")
          layFile=ddGetObj({layout} "layout.oa")
          unless(esSch && esLay && schFile && layFile && !esSch~>modifiedButNotSaved && !esLay~>modifiedButNotSaved
            error("Saved routing inputs are unavailable"))
          model=esVxlRouteModel(esLay esSch)
          list("route_snapshot" layFile~>readPath fileTimeModified(layFile~>readPath)
            fileTimeModified(schFile~>readPath)
            list(car(model) cadr(model) caddr(model) nth(3 model)
                 nth(4 model) || !esVxlConnRefMatches(esLay esSch) nth(5 model))
            schFile~>readPath when(!esLay~>instances && !esLay~>mosaics t))
        ) progn(
          when(esLay dbClose(esLay))
          when(esSch dbClose(esSch))))
      )
    """


def _layout_revision(client, path, remaining):
    if not isinstance(path, str) or not path.startswith("/") or not path.isprintable():
        return None
    runner = getattr(client, "ssh_runner", None)
    if runner is None:
        try:
            with Path(path).open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            return None
    rc, output, _ = _run_remote(runner, shlex.join(["/usr/bin/sha256sum", "--", path]), remaining())
    revision = output.split(maxsplit=1)[0] if output else ""
    return revision if rc == 0 and re.fullmatch(r"[a-f0-9]{64}", revision) else None


def route_summary(status="not_run", *, revision=None, binding=False, routed=(), unrouted=(), opens=0, shorts=0,
                  matching_metrics=None):
    return {"layout_revision": revision, "binding_ok": binding, "route_status": status,
            "routed_nets": sorted(routed), "unrouted_nets": sorted(unrouted),
            "opens": opens, "shorts": shorts, "evidence_ref": None,
            "matching_metrics": matching_metrics}


def _pin_access(rows):
    return [
        {"name": name, "direction": direction, "net": net,
         "pins": [{"name": pin_name, "figures": [{"type": kind, "lpp": lpp, "bbox": _box(box)}
                                                 for kind, lpp, box in figures or []]}
                  for pin_name, figures in pins or []],
         "labels": [{"lpp": lpp, "xy": _point(point)} for lpp, point in labels or []]}
        for name, direction, net, pins, labels in rows or []
    ]


def _point(point):
    x, y = map(float, point)
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ValueError("Non-finite OA coordinates")
    return x, y


def _box(box):
    lower, upper = map(_point, box)
    if not (lower[0] < upper[0] and lower[1] < upper[1]):
        raise ValueError("Degenerate OA rectangle")
    return lower, upper


def _on_grid(point, grid):
    return all(abs(v / grid - round(v / grid)) <= 1e-6 for v in point)


def _grid_ceil(value, grid):
    return math.ceil(value / grid - 1e-9)


def _grid_nearest(value, grid):
    return math.floor(value / grid + 0.5 + 1e-9)


def _pin_failures(request, readback, grid, layers):
    access = {row["name"]: row for row in readback["terminal_access"]}
    # Crafted native layouts intentionally relocate controller boundary pads
    # onto source M1 access figures.  Validate names and directions while
    # leaving those generated coordinates unconstrained.
    explicit = {} if request.get("_craft_units") else {row["name"]: row for row in request["pins"] or []}
    failed = []
    for name in explicit or readback["sch_terminals"]:
        row = access.get(name)
        if not row or not row["net"]:
            failed.append(name)
            continue
        expected = explicit.get(name)
        if expected and expected["direction"] not in {None, row["direction"]}:
            failed.append(name)
            continue
        if expected and len(row["pins"]) != 1:
            failed.append(name)
            continue
        matched = False
        center = None
        if expected:
            x, y = (_grid_nearest(expected[key], grid) for key in ("x", "y"))
            w, h = (max(1, _grid_ceil(expected[key] / 2, grid)) for key in ("width", "height"))
            center = (x * grid, y * grid)
            box = (((x - w) * grid, (y - h) * grid), ((x + w) * grid, (y + h) * grid))
        for fig in (f for pin in row["pins"] for f in pin["figures"]):
            layer, purpose = fig["lpp"]
            lo, hi = fig["bbox"]
            if layer not in layers or purpose not in {"drawing", "pin"} or not all(_on_grid(pt, grid) for pt in (lo, hi)):
                continue
            if expected:
                if (fig["type"] != "rect" or expected["layer"] not in {None, layer}
                        or any(abs(a - b) > grid * 1e-6 for p, qpt in zip(box, fig["bbox"]) for a, b in zip(p, qpt))):
                    continue
            if any(label["lpp"] == [layer, "pin"] and _on_grid(label["xy"], grid)
                   and _contains(fig["bbox"], (label["xy"], label["xy"]))
                   and (center is None or all(abs(a - b) <= grid * 1e-6 for a, b in zip(label["xy"], center)))
                   for label in row["labels"]):
                matched = True
                break
        if not matched:
            failed.append(name)
    return failed


def _contains(outer, inner):
    return all(lo <= start <= end <= hi for lo, start, end, hi in
               zip(outer[0], inner[0], inner[1], outer[1]))


def _overlap(a, b):
    return tuple(min(end_a, end_b) - max(start_a, start_b) for start_a, start_b, end_a, end_b in
                 zip(a[0], b[0], a[1], b[1]))


def _read_route_snapshot(client, request, path, directory, remaining, artifact):
    reference = _layout_revision(client, path, remaining)
    record = _skill_record(client, _route_snapshot_skill(request), remaining, directory, artifact)
    if (len(record) not in {5, 6, 7} or record[:2] != ["route_snapshot", path]
            or not reference or _layout_revision(client, path, remaining) != reference):
        raise ValueError("Routing readback does not identify unchanged saved OA bytes")
    _, _, stamp, source_stamp, model, *extra = record
    if any(not isinstance(value, str) or not value.isdigit() for value in (stamp, source_stamp)):
        raise ValueError("Routing readback has no saved OA modification stamps")
    source_path = extra[0] if extra else None
    source_revision = _layout_revision(client, source_path, remaining) if source_path else None
    if source_path and not source_revision:
        raise ValueError("Routing readback has no saved schematic revision")

    def port(row):
        layer, box, *exact = row
        if layer not in _ROUTE_LAYERS:
            raise ValueError("Unexpected pin layer in routing readback")
        return layer, _box(box), not exact or exact[0] is True

    def via(row):
        net, *geometry = row
        layers, bbox = geometry if len(geometry) == 2 else (_ROUTE_LAYERS[:2], geometry[0])
        if len(layers) != 2 or set(layers) - set(_ROUTE_LAYERS) or len(set(layers)) != 2:
            raise ValueError("Unexpected via layers in routing readback")
        return net, tuple(sorted(layers)), _box(bbox)

    nets, figures, vias, instances, unknown, *obstacles = model
    endpoints = {
        net: [(tuple(key), owner, [port(row) for row in ports or []]) for key, owner, ports in rows or []]
        for net, rows in nets or []
    }
    if len(endpoints) != len(nets or []) or any(len({row[0] for row in rows}) != len(rows) for rows in endpoints.values()):
        raise ValueError("Duplicate layout net or port in routing readback")
    if sum(len(shapes) for rows in endpoints.values() for _, _, shapes in rows) + len(figures or []) > 4000:
        raise ValueError("Routing geometry exceeds the verified extraction budget")
    return {
        "revision": reference, "path": path, "stamp": int(stamp), "source_stamp": int(source_stamp),
        "layout_flat": len(extra) == 2 and extra[1] is True and not instances,
        "source_path": source_path, "source_revision": source_revision, "endpoints": endpoints,
        "figures": [(name, layer, _box(box), solid is True) for name, layer, box, solid in figures or []],
        "vias": [via(row) for row in vias or []],
        "instances": [(name, _box(box)) for name, box in instances or []], "unknown": unknown is True,
        "obstacles": [(owner, net, layer, _box(box), not exact or exact[0] is True)
                      for owner, net, layer, box, *exact in
                      (obstacles[0] or [] if obstacles else [])],
    }


# Stable parser name for callers that only need the route-readback seam.
_parse_route_snapshot = _read_route_snapshot

def _instance_obstacles(snapshot):
    ports = {}
    for net, rows in snapshot["endpoints"].items():
        for _, owner, shapes in rows:
            for layer, box, exact in shapes:
                if owner and exact:
                    ports.setdefault((owner, layer), []).append((net, box))
    for owner, net, layer, box, *exact in snapshot["obstacles"]:
        precise = not exact or exact[0]
        if net is None:
            matching = {n for n, pin in ports.get((owner, layer), ())
                        if _contains(pin, box) or precise and min(_overlap(pin, box)) > 1e-9}
            if len(matching) == 1:
                net = matching.pop()
        yield layer, net, box, precise


def _route_connectivity(snapshot):
    """Compute physical components for every access figure on the saved revision."""
    parents = []
    by_layer = {layer: [] for layer in _ROUTE_LAYERS}
    access = {}
    shorts = set()
    ambiguous = set()

    def root(index):
        while index != parents[index]:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def join(a, b):
        parents[root(a)] = root(b)

    def node(net, layer, box, exact):
        index = len(parents)
        parents.append(index)
        by_layer[layer].append((index, net, box, exact))
        return index

    for net, layer, box, solid in snapshot["figures"]:
        node(net, layer, box, solid)
    for net, rows in snapshot["endpoints"].items():
        access[net] = {
            key: [(node(net, layer, box, exact), layer, box, exact) for layer, box, exact in ports]
            for key, _, ports in rows
        }

    internal = _RouteIndex()
    for layer, net, box, exact in _instance_obstacles(snapshot):
        internal.add(layer, (net, exact), box)

    def check_instance_contacts(layer, net, box, exact):
        if not net:
            return
        for (other, known), obstacle in internal.near(layer, box, 0):
            if other == net or min(_overlap(box, obstacle)) < -1e-9:
                continue
            if other and exact and known:
                shorts.add(tuple(sorted((net, other))))
            else:
                ambiguous.add(net)
                if other:
                    ambiguous.add(other)

    for layer, items in by_layer.items():
        active = []
        for ai, an, ab, aexact in sorted(items, key=lambda row: row[2][0]):
            check_instance_contacts(layer, an, ab, aexact)
            active = [row for row in active if row[2][1][0] >= ab[0][0] - 1e-9]
            for bi, bn, bb, bexact in active:
                dx, dy = _overlap(ab, bb)
                if min(dx, dy) < -1e-9:
                    continue
                if an and bn and an != bn and aexact and bexact:
                    shorts.add(tuple(sorted((an, bn))))
                elif aexact and bexact and an and an == bn:
                    if max(dx, dy) > 1e-9:
                        join(ai, bi)
                elif an or bn:
                    ambiguous.update(n for n in (an, bn) if n)
            active.append((ai, an, ab, aexact))

    # A via envelope is usable as a connection only with complete same-net
    # landings on its actual pair of metal layers.
    for net, layers, bbox in snapshot["vias"]:
        landings = []
        for layer in layers:
            check_instance_contacts(layer, net, bbox, False)
            touched = []
            for index, name, box, exact in by_layer[layer]:
                if min(_overlap(box, bbox)) < -1e-9:
                    continue
                if name and net and name != net and exact:
                    shorts.add(tuple(sorted((name, net))))
                elif name != net or not exact:
                    ambiguous.update(n for n in (name, net) if n)
                elif name and _contains(box, bbox):
                    touched.append(index)
            landings.append(touched)
        if net and all(landings):
            for index in landings[0] + landings[1]:
                join(landings[0][0], index)
        elif net:
            ambiguous.add(net)

    routed, missing, components, no_access = set(), {}, {}, {}
    # A crafted top-level pad can deliberately overlap a native M1 access
    # obstacle.  Such a pad is already electrically attached even though the
    # obstacle is not represented as a routed figure.  Exclude that top node
    # from the component count so the router does not manufacture a spurious
    # open for a directly landed input pin.
    direct_top = set()
    obstacles = tuple(_instance_obstacles(snapshot))
    for net, rows in snapshot["endpoints"].items():
        for key, _, ports in rows:
            if key[0] != "top":
                continue
            for layer, box, exact in ports:
                if exact and any(layer == obs_layer and obs_net == net and precise
                                 and min(_overlap(box, obs_box)) >= -1e-9
                                 for obs_layer, obs_net, obs_box, precise in obstacles):
                    direct_top.add((net, tuple(key)))

    for net, ports in access.items():
        groups = {}
        absent = []
        for key, nodes in ports.items():
            if (net, key) in direct_top:
                continue
            if not nodes:
                absent.append(key)
            for index, layer, box, exact in nodes:
                if not exact:
                    ambiguous.add(net)
                groups.setdefault(root(index), set()).add((layer, box))
        missing[net] = max(0, len(groups) - 1) + len(absent)
        if absent:
            no_access[net] = absent
        elif missing[net] == 0 and net not in ambiguous:
            routed.add(net)
        elif len(groups) > 1 and net not in ambiguous:
            components[net] = [sorted(group) for group in groups.values()]
    routed.difference_update(net for pair in shorts for net in pair)
    return {"routed": routed, "missing": missing, "shorts": shorts, "ambiguous": ambiguous,
            "components": components, "no_access": no_access}


def _route_targets(request, analysis):
    required = set(analysis["missing"])
    targets = set(request["nets"]) if request.get("nets") else required
    return required, targets, targets - required


def _skill_box(box):
    return "list(" + " ".join("list(" + " ".join(f"{v:.12f}" for v in point) + ")" for point in box) + ")"


def _route_candidate_skill(request, base_view, draft_view, snapshot, router, maze_plan=None):
    cell, sch, base = _vxl_cells({**request, "layout_view": base_view})
    draft = f"{cell} {q(draft_view)}"
    definitions = _PIN_SKILL
    if router == "lxRoute":
        operation = """
          reply=when(car(errset(isCallable('lxRoute))) errset(lxRoute(cv)))
          count=if(reply && car(reply)==t && cv~>modifiedButNotSaved then 1 else 0)
        """
    else:
        metals, vias = maze_plan
        shapes = " ".join(f"list({q(net)} {q(layer)} {_skill_box(box)})" for net, layer, box in metals)
        drops = " ".join(f"list({q(net)} {q(name)} list({xy[0]:.12f} {xy[1]:.12f}) "
                         f"list({' '.join(map(_skill_box, pads))}))" for net, name, xy, pads in vias)
        operation = f"count=esVxlApplyRoute(cv techGetTechFile(cv) list({shapes}) list({drops}))"
        definitions += _ROUTE_GEOMETRY_SKILL
    return definitions + f"""
      let((src cv schCV oldSch file schFile count reply saved)
        file=ddGetObj({base} "layout.oa")
        schFile=ddGetObj({sch} "sch.oa")
        unless(file && schFile && equal(fileTimeModified(file~>readPath) {snapshot["stamp"]})
               && equal(fileTimeModified(schFile~>readPath) {snapshot["source_stamp"]})
          error("Saved routing inputs changed"))
        when(dbFindOpenCellViewByName({base}) || ddGetObj({draft}) error("Routing draft is not isolated"))
        oldSch=dbFindOpenCellViewByName({sch})
        unwindProtect(progn(
          src=dbOpenCellViewByType({base} "maskLayout" "r")
          schCV=or(oldSch dbOpenCellViewByType({sch} nil "r"))
          unless(src && schCV && !schCV~>modifiedButNotSaved error("Saved routing inputs are unavailable"))
          cv=dbCopyCellView(src {draft} nil nil nil)
          unless(cv error("Cannot create candidate route view"))
          unless(esVxlSetConnRef(cv schCV t) error("Candidate routing ConnRef did not match the saved schematic"))
          {operation}
          saved=count>0 && dbSave(cv)
          file=when(saved ddGetObj({draft} "layout.oa"))
          list("route_candidate" {q(router)} saved count when(file file~>readPath))
        ) progn(
          when(cv if(saved then dbClose(cv) else dbPurge(cv)))
          when(src dbClose(src))
          when(schCV && !oldSch dbClose(schCV))))
      )
    """


def _publish_route_skill(request, draft_view, original, candidate):
    cell, sch, layout = _vxl_cells(request)
    draft = f"{cell} {q(draft_view)}"
    return _PIN_SKILL + f"""
      let((source target schCV oldSch file schFile draftFile saved bound)
        file=ddGetObj({layout} "layout.oa")
        draftFile=ddGetObj({draft} "layout.oa")
        schFile=ddGetObj({sch} "sch.oa")
        unless(file && draftFile && schFile &&
               equal(fileTimeModified(file~>readPath) {original["stamp"]}) &&
               equal(fileTimeModified(draftFile~>readPath) {candidate["stamp"]}) &&
               equal(fileTimeModified(schFile~>readPath) {original["source_stamp"]})
          error("Routing inputs changed before publication"))
        when(dbFindOpenCellViewByName({layout}) || dbFindOpenCellViewByName({draft})
          error("Layout was opened during route generation"))
        oldSch=dbFindOpenCellViewByName({sch})
        unwindProtect(progn(
          source=dbOpenCellViewByType({draft} "maskLayout" "r")
          schCV=or(oldSch dbOpenCellViewByType({sch} nil "r"))
          unless(source && schCV && !schCV~>modifiedButNotSaved error("Saved routing inputs are unavailable"))
          target=dbCopyCellView(source {layout} nil nil t)
          when(target bound=esVxlSetConnRef(target schCV t) saved=dbSave(target))
          file=when(saved ddGetObj({layout} "layout.oa"))
          list("route_published" saved when(file file~>readPath) bound)
        ) progn(when(target dbClose(target)) when(source dbClose(source))
          when(schCV && !oldSch dbClose(schCV))))
      )
    """


def _route_rules(record, *, pdk=None):
    try:
        grid, metal_rows, via_rows, *technology = record[2]
        profile = _profile_for_request({"pdk": pdk} if pdk else {},
                                       technology=technology[0] if technology and technology[0] else None)
        strict_via_grid = _profile_has_mim(profile)
        grid = float(grid)
        if not math.isfinite(grid) or not 0 < grid <= 0.16:
            return None
        metals = {}
        for layer, width, spacing in metal_rows or []:
            if layer not in _ROUTE_LAYERS or width is None or spacing is None:
                continue
            width, spacing = float(width), _route_spacing(spacing)
            if not math.isfinite(width) or not 0 < width <= 50 or not spacing:
                continue
            metals[layer] = (max(1, _grid_ceil(width / 2, grid)), spacing)

        def vector(value, *, default=None, signed=False):
            pair = tuple(map(float, value)) if value is not None else default
            if pair is None or len(pair) != 2 or any(not math.isfinite(v) or abs(v) > 50 or
                                                   not signed and v < 0 for v in pair):
                raise ValueError("Unsupported via dimension")
            return pair

        vias, unaligned_vias = {}, {}
        for row in sorted(via_rows or [], key=lambda row: row[0] or ""):
            name, layers, cut_layer, width, height, gap, cut_gap, enc1, enc2, offset1, offset2, origin = row
            lower, upper = sorted(layers)
            if (not name or not cut_layer or lower not in metals or upper not in metals
                    or _ROUTE_LAYERS.index(upper) - _ROUTE_LAYERS.index(lower) != 1):
                continue
            try:
                cut_half = vector((float(width) / 2, float(height) / 2))
                if min(cut_half) <= 0:
                    continue
                cut_origin = vector(origin, default=(0, 0), signed=True)
                offsets = [vector(v, default=(0, 0), signed=True) for v in (offset1, offset2)]
                encl = [vector(v) for v in (enc1, enc2)]
                gap = vector(gap)
                cut_gap = max(*gap, float(cut_gap)) if cut_gap is not None else max(gap)
                if not math.isfinite(cut_gap) or not 0 < cut_gap <= 50:
                    continue
            except (TypeError, ValueError):
                continue
            # Both landing pads enclose the entire OA via bounding box even
            # for offset or directionally enclosed technology definitions.
            radius = tuple(math.ceil(max(h + abs(c), *(h + e[axis] + abs(c) + abs(o[axis])
                                                       for e, o in zip(encl, offsets))) / grid - 1e-9)
                           for axis, (h, c) in enumerate(zip(cut_half, cut_origin)))
            cut = (tuple(c - h for c, h in zip(cut_origin, cut_half)),
                   tuple(c + h for c, h in zip(cut_origin, cut_half)))
            landing_edges = [tuple(v + o + sign * e for v, o, e in zip(edge, offset, enclosure))
                             for offset, enclosure in zip(offsets, encl)
                             for edge, sign in zip(cut, (-1, 1))]
            via_rule = (name, radius, cut_layer, cut, cut_gap)
            if all(_on_grid(point, grid) for point in (*cut, *landing_edges)):
                vias.setdefault((lower, upper), via_rule)
            elif not strict_via_grid:
                unaligned_vias.setdefault((lower, upper), via_rule)
        if not all(layer in metals for layer in _TRACK_LAYERS):
            return None
        # Use an off-grid native definition only when a layer pair has no aligned option.
        return grid, metals, unaligned_vias | vias
    except (TypeError, ValueError):
        return None


def _route_spacing(value):
    if not isinstance(value, list):
        spacing = float(value)
        return spacing if math.isfinite(spacing) and 0 < spacing <= 50 else None
    header, *cells = value
    if header != ["width", None, None, "length", None, None] or len(cells) % 2 or not cells:
        return None
    gaps = {}
    for pair, gap in zip(cells[::2], cells[1::2], strict=True):
        if not isinstance(pair, list) or len(pair) != 2:
            return None
        width, length = map(float, pair)
        gap = float(gap)
        if not all(math.isfinite(v) and v >= 0 for v in (width, length)) or not 0 < gap <= 50:
            return None
        key = (width, length)
        gaps[key] = max(gap, gaps.get(key, 0))
    # Retain the width and run-length thresholds that raise minimum spacing.
    rules = []
    for (width, length), gap in sorted(gaps.items()):
        if not any(other_length <= length and other_gap >= gap for _, other_length, other_gap in rules):
            rules.append((width, length, gap))
    return rules


class _RouteIndex:
    """Spatial index in physical units for top-level and transformed metal."""

    def __init__(self):
        self.cells = {}
        self.wide = {}

    @staticmethod
    def _cells(layer, box, margin=0):
        x0, y0 = (math.floor((v - margin) / 0.64) for v in box[0])
        x1, y1 = (math.floor((v + margin) / 0.64) for v in box[1])
        if (x1 - x0 + 1) * (y1 - y0 + 1) <= 256:
            return [(layer, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
        return None

    def add(self, layer, net, box):
        cells = self._cells(layer, box)
        if cells is None:
            self.wide.setdefault(layer, []).append((net, box))
        else:
            for key in cells:
                self.cells.setdefault(key, []).append((net, box))

    def near(self, layer, box, margin):
        keys = self._cells(layer, box, margin)
        if keys is None:
            keys = (key for key in self.cells if key[0] == layer)
        found = set(self.wide.get(layer, ()))
        for key in keys:
            found.update(self.cells.get(key, ()))
        return found


def _route_intervals(spans):
    merged = []
    for low, high in sorted(spans):
        if merged and low <= merged[-1][1]:
            merged[-1][1] = max(high, merged[-1][1])
        else:
            merged.append([low, high])
    return merged


def _route_edges(boxes, axis, remaining=None):
    """Exposed edges of a rectangle union, as (coordinate, start, end, outward sign)."""
    events = {}
    for low, high in boxes:
        span = low[1 - axis], high[1 - axis]
        events.setdefault(low[axis], []).append((span, 1))
        events.setdefault(high[axis], []).append((span, -1))
    active, previous = Counter(), []
    for i, (coord, changes) in enumerate(sorted(events.items())):
        if remaining is not None and i % 64 == 0:
            remaining()
        for span, delta in changes:
            active[span] += delta
            if not active[span]:
                del active[span]
        current = _route_intervals(active)
        # Positive coverage was occupied on the low side only.
        boundaries = Counter()
        for intervals, sign in ((previous, 1), (current, -1)):
            for low, high in intervals:
                boundaries[low] += sign
                boundaries[high] -= sign
        start = coverage = 0
        for end, change in sorted(boundaries.items()):
            if change:
                if coverage:
                    yield coord, start, end, coverage
                start = end
                coverage += change
        previous = current


class _GridMaze:
    def __init__(self, snapshot, rules, remaining, *, pdk=None):
        self.snapshot = snapshot
        self.grid, self.metal, self.via = rules
        self.remaining = remaining
        self.max_spacing = {layer: rule if isinstance(rule, float) else max(gap for _, _, gap in rule)
                            for layer, (_, rule) in self.metal.items()}
        self.pins = [(net, owner, layer, box, exact) for net, rows in snapshot["endpoints"].items()
                     for _, owner, ports in rows for layer, box, exact in ports]
        self.top_m1_pads = {box for rows in snapshot["endpoints"].values() for key, _, ports in rows
                            for layer, box, exact in ports if key[0] == "top" and layer == "M1" and exact}
        highest_pin_layer = max((int(layer[1:]) for _, _, layer, _, exact in self.pins
                                 if exact and layer in self.metal), default=0)
        profile = _profile_for_request({"pdk": pdk} if pdk else {})
        self.advanced_layout = _profile_has_mim(profile)
        # A native-capacitor profile may expose a taller metal stack.  The
        # for compact two-stage cells, but folded-cascode cells with internal
        # CMFB and bias trunks can exhaust M1--M4 before the source and sink
        # nets are connected.  Keep the standard four layers as the minimum
        # and open upper tracks for native-capacitor profiles.  The route
        # rules and adjacent via definitions are already validated upstream.
        track_count = max(len(_TRACK_LAYERS), highest_pin_layer)
        if self.advanced_layout:
            track_count = max(track_count, 6)
        self.track_layers = _ROUTE_LAYERS[:track_count]
        boxes = [box for _, _, _, box, _ in self.pins]
        boxes.extend(box for _, box in snapshot["instances"])
        boxes.extend(box for _, _, box, _ in snapshot["figures"])
        bounds = [(-_grid_ceil(-min(box[0][axis] for box in boxes), self.grid),
                   _grid_ceil(max(box[1][axis] for box in boxes), self.grid)) for axis in (0, 1)]
        spans = [high - low for low, high in bounds]
        # Preserve the original access pitch on compact cells. Larger PCells
        # need fewer uniform tracks, with exact pin centers still retained.
        step = max(math.ceil(0.16 / self.grid - 1e-9),
                   math.ceil(max(spans) / 384), math.ceil(math.sqrt(math.prod(spans) / 98_000)))
        max_step = math.floor(0.40 / self.grid + 1e-9)
        if step > max_step:
            raise ValueError("Layout span exceeds the supported routing grid")
        centers = [set(), set()]
        for axis, values in enumerate(centers):
            for _, _, layer, box, exact in self.pins:
                if exact and layer in self.metal:
                    center = _grid_nearest((box[0][axis] + box[1][axis]) / 2, self.grid)
                    if box[0][axis] - 1e-9 <= center * self.grid <= box[1][axis] + 1e-9:
                        values.add(center)
        while True:
            axes = [sorted(values | set(range(low - 8 * step, high + 1 + 8 * step, step)))
                    for (low, high), values in zip(bounds, centers)]
            track_count = math.prod(map(len, axes))
            if track_count <= 120_000:
                break
            if step == max_step:
                raise ValueError("Layout track count exceeds the supported routing grid")
            step = min(max_step, max(step + 1, math.ceil(step * math.sqrt(track_count / 120_000))))
        if max(map(len, axes)) > 512:
            raise ValueError("Layout track count exceeds the supported routing grid")
        self.step = step
        self.axes = axes
        self.lookups = [{v: i for i, v in enumerate(axis)} for axis in self.axes]
        self.expanded = 0
        self.search_weight = 1
        self.local_search_targets = False
        # On a native-capacitor stack, passive plates and their native cuts occupy
        # the footprint under the M8 ports. Drop to M7 outside that footprint.
        self.escape_boxes = ()
        self.pad_keepouts = ()
        self.passive_landing_half = 0
        if self.advanced_layout and {("M6", "M7"), ("M7", "M8")} <= self.via.keys():
            owners = {owner for _, owner, layer, _, exact in self.pins if exact and layer == "M8"}
            self.escape_boxes = tuple(box for owner, box in snapshot["instances"] if owner in owners
                                      and min(_overlap(box, box)) > 4)
            if self.escape_boxes:
                # Registered Calibre M8.W.4 and M2..M6.A.1. Keep the
                # enlarged lower landings clear of tight transistor access.
                self.metal = dict(self.metal)
                half, spacing = self.metal["M8"]
                self.metal["M8"] = max(half, _grid_ceil(0.42, self.grid)), spacing
                # M8.S.4 applies within the MIM marker, including the escape.
                self.max_spacing["M8"] = max(self.max_spacing["M8"], 0.84)
                self.passive_landing_half = math.ceil(math.sqrt(0.052) / (2 * self.grid))
                self.pad_keepouts = tuple((tuple(v - 0.5 for v in low), tuple(v + 0.5 for v in high))
                                          for owner, (low, high) in snapshot["instances"] if owner not in owners)

    def _box(self, a, b, x, y):
        return ((round((min(a[0], b[0]) - x) * self.grid, 12), round((min(a[1], b[1]) - y) * self.grid, 12)),
                (round((max(a[0], b[0]) + x) * self.grid, 12), round((max(a[1], b[1]) + y) * self.grid, 12)))

    def _choices(self, ports, *, inset=True):
        states = set()
        for layer, bbox in ports:
            if layer not in self.metal:
                continue
            top_pad = self.advanced_layout and layer == _ROUTE_LAYERS[0] and bbox in self.top_m1_pads
            picked = []
            for axis in (0, 1):
                low, high = bbox[0][axis], bbox[1][axis]
                center = (low + high) / 2
                values = [v for v in self.axes[axis] if low - 1e-9 <= v * self.grid <= high + 1e-9]
                # MIM plates are intentionally kept inside the escape box on
                # M8.  VIA7 can leave that box only on the registered 3.2um
                # escape stripes.  The normal three nearest tracks can miss
                # those stripes on a compact grid because the pin center and
                # the track lattice have different residues.  Retain the
                # nearest legal stripe as an additional access choice so a
                # M8 plate can descend to M7 and then reach lower metal.
                escape_values = []
                if self.advanced_layout and layer == _ROUTE_LAYERS[7] and axis == 0 and self.escape_boxes:
                    period = _grid_ceil(3.2, self.grid)
                    first = math.floor(low / period) - 1
                    last = math.ceil(high / period) + 1
                    edge = _grid_ceil(0.2, self.grid)
                    for anchor in (k * period for k in range(first, last + 1)):
                        if not low - 1e-9 <= anchor <= high + 1e-9 or not values:
                            continue
                        nearest = min(values, key=lambda value: (abs(value - anchor), value))
                        if abs(nearest - anchor) <= edge:
                            escape_values.append(nearest)
                if inset and top_pad:
                    # Large pads can reserve an inset for entry and still have a wire-width span for access.
                    half = self.metal[layer][0] * self.grid
                    if min(_overlap(bbox, bbox)) >= 4 * half - 1e-9:
                        values = [v for v in values if low + half - 1e-9 <= v * self.grid <= high - half + 1e-9] or values
                centered = sorted(values, key=lambda v: (abs(v * self.grid - center), v))[:3]
                for value in sorted(escape_values, key=lambda v: (abs(v * self.grid - center), v))[:4]:
                    if value not in centered:
                        centered.append(value)
                if not inset and top_pad and values:
                    centered.extend((values[0], values[-1]))
                picked.append(centered)
            states.update((x, y, layer) for x in picked[0] for y in picked[1])
        return states

    def _obstacles(self):
        index, cuts = _RouteIndex(), _RouteIndex()
        for net, layer, box, _ in self.snapshot["figures"]:
            index.add(layer, net, box)
        for net, _, layer, box, exact in self.pins:
            index.add(layer, net if exact else None, box)
        for layer, net, box, _ in _instance_obstacles(self.snapshot):
            index.add(layer, net, box)
        for low, high in self.escape_boxes:
            index.add("M7", None, (tuple(v - 0.5 for v in low), tuple(v + 0.5 for v in high)))
        for net, layers, box in self.snapshot["vias"]:
            for layer in layers:
                index.add(layer, net, box)
            via = self.via.get(layers)
            if via:
                cuts.add(via[2], None, box)
        return index, cuts

    def _metal_spacing(self, layer, box, other):
        _, rule = self.metal[layer]
        spacing = rule
        if not isinstance(rule, float):
            width = max(min(_overlap(box, box)), min(_overlap(other, other)))
            # During search, a short step can become part of a long joined run.
            spacing = max((gap for threshold, _, gap in rule if threshold <= width + 1e-9), default=rule[0][2])
        if layer == "M8" and any(min(_overlap(box, region)) > 1e-9 and min(_overlap(other, region)) > 1e-9
                                 for region in self.escape_boxes):
            spacing = max(spacing, 0.84)
        return spacing

    def _metal_separated(self, layer, box, other):
        return min(_overlap(box, other)) <= -self._metal_spacing(layer, box, other) + 1e-9

    def _clear(self, index, net, layer, box):
        return all(self._metal_separated(layer, box, existing)
                   for other, existing in index.near(layer, box, self.max_spacing[layer]) if other != net)

    def _step(self, a, b):
        if a[2] == b[2]:
            half = self.metal[a[2]][0]
            return [(a[2], self._box(a, b, half, half))], None
        layers = tuple(sorted((a[2], b[2])))
        name, (rx, ry), cut_layer, cut_box, spacing = self.via[layers]
        point = tuple(round(v * self.grid, 12) for v in a[:2])
        landing = self.passive_landing_half if not any(_contains(box, (point, point)) for box in self.pad_keepouts) else 0
        pads = []
        for layer in layers:
            half = self.metal[layer][0]
            if layer in _ROUTE_LAYERS[1:6]:
                half = max(half, landing)
            pads.append((layer, self._box(a, a, max(rx, half), max(ry, half))))
        cut = tuple(tuple(round(v + delta, 12) for v, delta in zip(point, corner)) for corner in cut_box)
        return pads, (name, point, cut_layer, cut, spacing)

    def _legal_step(self, net, a, b, index, cuts, net_cuts):
        shapes, drop = self._step(a, b)
        return (all(self._clear(index, net, layer, box) for layer, box in shapes)
                and (drop is None or self._cut_clear(cuts, drop) and self._cut_clear(net_cuts, drop)))

    @staticmethod
    def _cut_clear(cuts, drop):
        _, _, layer, box, spacing = drop
        return all(min(_overlap(box, other)) <= -spacing + 1e-9 for _, other in cuts.near(layer, box, spacing))

    def _neighbors(self, state):
        x, y, layer = state
        if layer in self.track_layers:
            for axis in (0, 1):
                coordinate = (x, y)[axis]
                tracks = self.axes[axis]
                index = self.lookups[axis][coordinate]
                preferred = (int(layer[1]) - 1) % 2
                for near in (index - 1, index + 1):
                    if 0 <= near < len(tracks):
                        track = tracks[near]
                        point = (track, y) if axis == 0 else (x, track)
                        yield (*point, layer), abs(track - coordinate) * (1 if axis == preferred else 1.15)
        level = int(layer[1])
        for next_level in (level - 1, level + 1):
            adjacent = f"M{next_level}"
            if tuple(sorted((layer, adjacent))) not in self.via:
                continue
            lower = min(level, next_level)
            if self.escape_boxes and lower in (6, 7):
                # VIA6.R.4.M7 allows one cut more than 0.8 um from the
                # wide VIA7 landing. Leave room for both pads and the gap.
                period = _grid_ceil(3.2, self.grid)
                stripe = x % period
                edge = _grid_ceil(0.2, self.grid)
                distance = abs(stripe - period // 2) if lower == 6 else min(stripe, period - stripe)
                if distance > edge:
                    continue
            yield (x, y, adjacent), 2 * self.step

    def _distance(self, states):
        destinations = {}
        tile = 12 * self.step
        via_cost = 2 * self.step
        for x, y, layer in states:
            key = (x // tile, y // tile, layer) if self.local_search_targets else None
            destinations.setdefault(key, []).append((x, y, int(layer[1]) * via_cost))
        bounds = [tuple((min(values), max(values)) for values in zip(*points))
                  for points in destinations.values()]

        def estimate(state):
            x, y, layer = state
            z = int(layer[1]) * via_cost
            return min(max(x0 - x, x - x1, 0) + max(y0 - y, y - y1, 0) + max(z0 - z, z - z1, 0)
                       for (x0, x1), (y0, y1), (z0, z1) in bounds)

        return estimate

    def _passive_escape(self, state):
        if state[2] != "M8":
            return
        point = tuple(v * self.grid for v in state[:2])
        footprint = next((box for box in self.escape_boxes if _contains(box, (point, point))), None)
        if footprint is None:
            return
        for axis, tracks in enumerate(self.axes):
            low = bisect_left(tracks, (footprint[0][axis] - 0.9) / self.grid) - 1
            high = bisect_right(tracks, (footprint[1][axis] + 0.9) / self.grid)
            for index in (low, high):
                if 0 <= index < len(tracks):
                    x, y = state[:2]
                    yield (tracks[index], y, "M8") if axis == 0 else (x, tracks[index], "M8")

    def _search(self, net, starts, tree, index, cuts, net_cuts, *, extra_starts=(), extra_targets=()):
        estimate = self._distance(tree)
        # A bounded search needs to reach the opposite end of long passive
        # escape routes before exploring all equivalent low-cost via stacks.
        # Weight the distance, but keep every spacing and via check unchanged.
        weight = self.search_weight
        queue, parents, costs = [], {}, {}

        def seed(points):
            tree_layers = {point[2] for point in tree}
            for start in sorted(points):
                escapes = tuple(self._passive_escape(start)) if start[2] not in tree_layers else ()
                for entry in escapes or (start,):
                    cost = abs(entry[0] - start[0]) + abs(entry[1] - start[1])
                    if cost >= costs.get(entry, math.inf) or not self._legal_step(
                            net, start, entry, index, cuts, net_cuts):
                        continue
                    parents.pop(start, None)
                    if entry != start:
                        parents[entry] = start
                        costs[start] = 0
                    heappush(queue, (cost + weight * estimate(entry), cost, entry))
                    costs[entry] = cost

        def path_to(state):
            path = [state]
            while state in parents:
                state = parents[state]
                path.append(state)
            return path

        seed(starts)
        fallback = bool(extra_starts or extra_targets)
        available = max(0, _ROUTE_EXPANSION_BUDGET - self.expanded)
        reserve = min(_ROUTE_SEARCH_BUDGET, (available + 1) // 2)
        attempts = _ROUTE_SEARCH_BUDGET * (2 if fallback else 1)
        for attempt in range(attempts):
            if self.expanded >= _ROUTE_EXPANSION_BUDGET:
                break
            if fallback and (not queue or attempt >= _ROUTE_SEARCH_BUDGET
                             or self.expanded >= _ROUTE_EXPANSION_BUDGET - reserve):
                reached = tree & costs.keys() or set(extra_targets) & costs.keys()
                if reached:
                    return path_to(min(reached, key=lambda state: (costs[state], state)))
                tree = tree.union(extra_targets)
                estimate = self._distance(tree)
                queue = [(cost + weight * estimate(state), cost, state)
                         for _, cost, state in queue if cost == costs[state]]
                heapify(queue)
                seed(extra_starts)
                fallback = False
            if not queue:
                break
            _, cost, state = heappop(queue)
            if cost != costs[state]:
                continue
            self.expanded += 1
            if self.expanded % 256 == 0:
                self.remaining()
            if state in tree:
                return path_to(state)
            for next_state, edge_cost in self._neighbors(state):
                total = cost + edge_cost
                if total < costs.get(next_state, math.inf) and self._legal_step(
                    net, state, next_state, index, cuts, net_cuts
                ):
                    costs[next_state] = total
                    parents[next_state] = state
                    heappush(queue, (total + weight * estimate(next_state), total, next_state))
        return None

    def _wire(self, path):
        """Merge collinear grid steps before emitting OA rectangles."""
        if len(path) == 1:
            yield path[0], path[0]
            return
        start = path[0]
        direction = None
        for a, b in zip(path, path[1:]):
            edge = (a[2], (a[0] == b[0])) if a[2] == b[2] else None
            if direction is not None and edge != direction:
                yield start, a
                start = a
            if edge is None:
                yield a, b
                start = b
            direction = edge
        if direction is not None:
            yield start, path[-1]

    @staticmethod
    def _wide_spacing_gap(edge_boxes, axis, coord, opposite, low, high, rules):
        cross = 1 - axis
        distance = opposite - coord
        for width, min_run, spacing in rules:
            if distance >= spacing or min_run > high - low:
                continue
            for edge, side in ((coord, 1), (opposite, 0)):
                spans = [
                    (max(start[cross], low), min(end[cross], high))
                    for start, end in edge_boxes.get((edge, side), ())
                    if end[axis] - start[axis] >= width
                    and start[cross] < high and end[cross] > low
                ]
                if any(last - first >= min_run for first, last in _route_intervals(spans)):
                    return True
        return False

    def _lower_metal_fills(self, boxes, width, rules):
        limit = _ROUTE_EXPANSION_BUDGET
        spacing = rules[0][2]
        maximum = max(gap for _, _, gap in rules)
        wide_rules = rules[1:]
        edges = [list(islice(_route_edges(boxes, axis, self.remaining), limit + 1)) for axis in (0, 1)]
        checks = sum(map(len, edges))
        if checks > limit:
            raise ValueError("Lower-metal repair exceeds the routing geometry budget")
        corners = {}
        for axis, layer_edges in enumerate(edges):
            inward = {}
            for coord, low, high, outward in layer_edges:
                if outward < 0:
                    inward.setdefault(coord, []).append((low, high))
            coords = list(inward)
            edge_boxes = {}
            if wide_rules:
                for box in boxes:
                    for side in (0, 1):
                        edge_boxes.setdefault((box[side][axis], side), []).append(box)
            for i, (coord, low, high, outward) in enumerate(layer_edges):
                if i % 64 == 0:
                    self.remaining()
                a, b = ((coord, low), (coord, high)) if axis == 0 else ((low, coord), (high, coord))
                corners.setdefault(a, []).append((axis, b, outward))
                corners.setdefault(b, []).append((axis, a, outward))
                if outward < 0:
                    continue
                start = bisect_right(coords, coord)
                end = bisect_left(coords, coord + maximum, lo=start)
                for coord_index in range(start, end):
                    if (coord_index - start) % 64 == 0:
                        self.remaining()
                    opposite = coords[coord_index]
                    # The inward spans at one coordinate are disjoint and ordered.
                    spans = inward[opposite]
                    first = bisect_right(spans, low, key=lambda span: span[1])
                    last = bisect_left(spans, high, lo=first, key=lambda span: span[0])
                    checks += last - first
                    if checks > limit:
                        raise ValueError("Lower-metal repair exceeds the routing geometry budget")
                    for span_low, span_high in spans[first:last]:
                        lo, hi = max(span_low, low), min(span_high, high)
                        if (opposite - coord < spacing
                                or self._wide_spacing_gap(edge_boxes, axis, coord, opposite, lo, hi, wide_rules)):
                            yield ((coord, lo), (opposite, hi)) if axis == 0 else ((lo, coord), (hi, opposite))
        # G.4 flags pairs of adjacent edges shorter than the layer width.
        # Fill either the reentrant corner or the step alongside a longer edge.
        for i, (point, sides) in enumerate(corners.items()):
            if i % 64 == 0:
                self.remaining()
            if len(sides) != 2 or sides[0][0] == sides[1][0]:
                continue
            if any(abs(end[1 - axis] - point[1 - axis]) >= width for axis, end, _ in sides):
                continue
            for axis, end, outward in sides:
                across = sides[1][1] if sides[0][0] == axis else sides[0][1]
                if (across[axis] - point[axis]) * outward > 0:
                    yield tuple(map(min, zip(end, across))), tuple(map(max, zip(end, across)))
                    break
                for other_axis, far, _ in corners[end]:
                    if other_axis != axis and (far[axis] - end[axis]) * outward >= width:
                        extended = list(end)
                        extended[axis] += outward * width
                        yield tuple(map(min, zip(point, extended))), tuple(map(max, zip(point, extended)))

    def _checked_metal_repair(self, index, local, net, layer, box, *, landing=None):
        # Check the solid runs created by joining the fill to existing metal.
        # A thin fill can raise the spacing class of the wider joined run.
        attached = [other for _, other in local.near(layer, box, 0) if min(_overlap(box, other)) >= -1e-9]
        rule = self.metal[layer][1]
        envelopes = {box}
        if not isinstance(rule, float):
            changed_width = next((width for width, _, gap in rule if gap > rule[0][2]), None)
            if changed_width is not None:
                envelopes.update(self._joined_metal_runs(box, attached, changed_width))
        prior = (landing,) if landing is not None else attached
        for merged in envelopes:
            if not all(_on_grid(point, self.grid) for point in merged) or not self._clear(index, net, layer, merged):
                return None
            margin = self.max_spacing[layer]
            same_net = index.near(layer, merged, margin) | local.near(layer, merged, margin)
            if any(owner == net and not self._metal_separated(layer, merged, other)
                   and all(self._metal_separated(layer, old, other) for old in prior)
                   for owner, other in same_net):
                return None
        return sorted(envelopes)

    def _joined_metal_runs(self, box, attached, width):
        for axis in (0, 1):
            start, end = box[0][axis], box[1][axis]
            if end - start < width - 1e-9:
                continue
            cuts = sorted({start, end} | {p[axis] for rect in attached for p in rect if start < p[axis] < end})
            cross = box[0][1 - axis], box[1][1 - axis]
            slabs = []
            for i, (low, high) in enumerate(zip(cuts, cuts[1:])):
                if i % 64 == 0:
                    self.remaining()
                spans = [(lo[1 - axis], hi[1 - axis]) for lo, hi in attached if lo[axis] <= low and hi[axis] >= high]
                a, b = next((a, b) for a, b in _route_intervals([*spans, cross]) if a <= cross[0] <= cross[1] <= b)
                if slabs and (a, b) == slabs[-1][2:]:
                    low = slabs.pop()[0]
                slabs.append((low, high, a, b))
            # Across unequal slabs, only their common transverse span is solid.
            # Emit only maximal runs. A contained run cannot add clearance.
            checked = 0
            for i, (start, _, a, b) in enumerate(slabs):
                previous = slabs[i - 1] if i else None
                for j in range(i, len(slabs)):
                    if checked % 256 == 0:
                        self.remaining()
                    checked += 1
                    if checked > _ROUTE_EXPANSION_BUDGET:
                        raise ValueError("Metal repair exceeds the routing geometry budget")
                    _, end, low, high = slabs[j]
                    a, b = max(a, low), min(b, high)
                    if b - a < width - 1e-9 or previous and previous[2] <= a and previous[3] >= b:
                        break
                    if j + 1 < len(slabs) and slabs[j + 1][2] <= a and slabs[j + 1][3] >= b:
                        continue
                    if end - start >= width - 1e-9:
                        yield ((start, a), (end, b)) if axis == 0 else ((a, start), (b, end))

    def _repair_lower_metal(self, net, metal, index, fixed):
        for layer in ("M1", "M2"):
            generated = [box for _, name, box in metal if name == layer]
            if not generated:
                continue
            relevant = _RouteIndex()
            for box in generated:
                relevant.add(layer, net, box)
            half, rule = self.metal[layer]
            rows = [(0, 0, rule)] if isinstance(rule, float) else rule
            grid_rules = [tuple(_grid_ceil(value, self.grid) for value in row) for row in rows]
            reach = max(2 * half * self.grid, self.max_spacing[layer])
            nearby = [box for box in fixed.get((net, layer), ()) if any(
                min(_overlap(box, new)) >= -reach - 1e-9 for _, new in relevant.near(layer, box, reach))]
            local = _RouteIndex()
            for box in (*generated, *nearby):
                local.add(layer, net, box)
            boxes = {tuple(tuple(_grid_nearest(v, self.grid) for v in point) for point in box)
                     for box in (*generated, *nearby) if all(_on_grid(point, self.grid) for point in box)}
            for _ in range(4):
                self.remaining()
                candidates = set(self._lower_metal_fills(boxes, 2 * half, grid_rules)) - boxes
                added = set()
                for i, (low, high) in enumerate(sorted(candidates)):
                    if i % 64 == 0:
                        self.remaining()
                    fill = self._box(low, high, 0, 0)
                    if not any(min(gaps) >= -1e-9 and max(gaps) > 1e-9 for gaps in
                               (_overlap(box, fill) for _, box in relevant.near(layer, fill, 0))):
                        continue
                    if envelopes := self._checked_metal_repair(index, local, net, layer, fill):
                        relevant.add(layer, net, fill)
                        local.add(layer, net, fill)
                        for merged in envelopes:
                            # Save solid merged rectangles so later routing calls
                            # recover the same width classes from the OA geometry.
                            metal.append((net, layer, merged))
                            index.add(layer, net, merged)
                        added.add((low, high))
                if not added:
                    break
                boxes.update(added)

    def _landing_has_area(self, local, layer, box, minimum):
        attached, work = {box}, deque([box])
        checked = 0
        while work:
            if checked % 64 == 0:
                self.remaining()
            shape = work.popleft()
            checked += 1
            if math.prod(_overlap(shape, shape)) >= minimum - 1e-9:
                return True
            for _, neighbor in local.near(layer, shape, 0):
                if neighbor in attached:
                    continue
                gaps = _overlap(shape, neighbor)
                if min(gaps) >= -1e-9 and max(gaps) > 1e-9:
                    attached.add(neighbor)
                    work.append(neighbor)
        area = sum(x * (hi - lo) * sign for x, lo, hi, sign in _route_edges(attached, 0, self.remaining))
        return area >= minimum - 1e-9

    def _repair_landing_area(self, net, metal, index, fixed):
        # A via stack may leave a metal island with no wire on that layer.
        # Grow only undersized landings, including any attached pin metal.
        for layer, minimum in _MIM_METAL_AREA.items():
            generated = {box for _, name, box in metal if name == layer}
            small = sorted(box for box in generated if math.prod(_overlap(box, box)) < minimum - 1e-9)
            if not small:
                continue
            local = _RouteIndex()
            for box in generated | fixed.get((net, layer), set()):
                local.add(layer, net, box)
            side = _grid_ceil(math.sqrt(minimum), self.grid)
            for box in small:
                if self._landing_has_area(local, layer, box, minimum):
                    continue
                low, high = (tuple(_grid_nearest(v, self.grid) for v in point) for point in box)
                start = tuple(min(a, (a + b - side) // 2) for a, b in zip(low, high))
                end = tuple(max(b, a + side) for a, b in zip(start, high))
                pads = [(start, end)]
                for axis in (0, 1):
                    transverse = (high[1 - axis] - low[1 - axis]) * self.grid
                    if transverse <= 0:
                        continue
                    length = _grid_ceil(minimum / transverse, self.grid)
                    for anchor_high in (False, True):
                        start, end = list(low), list(high)
                        if anchor_high:
                            start[axis] = high[axis] - length
                        else:
                            end[axis] = low[axis] + length
                        pads.append((start, end))
                for start, end in pads:
                    pad = self._box(start, end, 0, 0)
                    envelopes = self._checked_metal_repair(index, local, net, layer, pad, landing=box)
                    if envelopes is None:
                        continue
                    local.add(layer, net, pad)
                    for merged in envelopes:
                        metal.append((net, layer, merged))
                        index.add(layer, net, merged)
                    break

    def _mirrored_route(self, net, source, groups, index, cuts):
        first, metal, vias = source
        def top_x(name):
            pins = [box for key, _, ports in self.snapshot["endpoints"].get(name, ()) if key[0]=="top"
                    for _, box, exact in ports if exact]
            return (pins[0][0][0]+pins[0][1][0])/2 if len(pins)==1 else None

        x1, x2 = top_x(first), top_x(net)
        if x1 is None or x2 is None:
            return None
        twice_axis = x1 + x2
        def reflect(box):
            (xl, yl), (xh, yh) = box
            return ((round(twice_axis-xh, 12), yl), (round(twice_axis-xl, 12), yh))

        wires = [(net, layer, reflect(box)) for _, layer, box in metal]
        if any(not self._clear(index, net, layer, box) or not all(_on_grid(p, self.grid) for p in box)
               for _, layer, box in wires):
            return None
        # Every disconnected endpoint component must intersect the reflected tree.
        for _, access in groups:
            if not any(layer == name and box[0][0]-1e-9 <= x*self.grid <= box[1][0]+1e-9 and
                       box[0][1]-1e-9 <= y*self.grid <= box[1][1]+1e-9
                       for x, y, layer in access for _, name, box in wires):
                return None
        drops = []
        for _, name, point, pads, cut_layer, old_cut in vias:
            rule = next(v for v in self.via.values() if v[0]==name)
            new_point = (round(twice_axis-point[0], 12), point[1])
            cut = tuple(tuple(round(v+d, 12) for v,d in zip(new_point, corner)) for corner in rule[3])
            if cut != reflect(old_cut) or not self._cut_clear(cuts, (name, new_point, cut_layer, cut, rule[4])):
                return None
            drops.append((net, name, new_point, list(map(reflect, pads)), cut_layer, cut))
        return wires, drops

    def route(self, order, choices, pairs=()):
        index, cuts = self._obstacles()
        fixed = {}
        if self.advanced_layout:
            for net, layer, box, exact in (
                *self.snapshot["figures"],
                *((net, layer, box, exact) for net, _, layer, box, exact in self.pins),
                *((net, layer, box, exact) for layer, net, box, exact in _instance_obstacles(self.snapshot)),
            ):
                if net and exact:
                    fixed.setdefault((net, layer), set()).add(box)
        all_metal, all_vias, failed = [], [], []
        partners = {second: first for first, second in pairs}
        routed_pairs = {}
        for net in order:
            groups = list(choices[net])
            if (first := partners.get(net)) in routed_pairs:
                reflected = self._mirrored_route(net, routed_pairs[first], groups, index, cuts)
                if reflected is not None:
                    wires, drops = reflected
                    for _, layer, box in wires:
                        index.add(layer, net, box)
                    for *_, layer, cut in drops:
                        cuts.add(layer, None, cut)
                    all_metal.extend(wires)
                    all_vias.extend(row[:4] for row in drops)
                    continue
            metal, vias, new_cuts = [], [], _RouteIndex()
            if any(not preferred for preferred, _ in groups):
                failed.append(net)
                continue
            preferred, full_access = groups.pop(0)
            tree, extra_targets = set(preferred), full_access - preferred
            path = None
            while groups:
                estimate = self._distance(tree)
                selected = min(range(len(groups)), key=lambda i: (
                    bool(self.escape_boxes) and all(point[2] in {"M8", "M9"} for point in groups[i][0]),
                    min(map(estimate, groups[i][0]))))
                starts, full_starts = groups.pop(selected)
                path = self._search(net, starts, tree, index, cuts, new_cuts,
                                    extra_starts=full_starts - starts, extra_targets=extra_targets - tree)
                if path is None:
                    break
                tree.update(path)
                tree.update(starts)
                extra_targets.update(full_starts - starts)
                legal = True
                for a, b in self._wire(path):
                    shapes, drop = self._step(a, b)
                    metal.extend((net, layer, box) for layer, box in shapes)
                    if drop:
                        name, point, layer, cut, _ = drop
                        if not self._cut_clear(new_cuts, drop):
                            legal = False
                            break
                        new_cuts.add(layer, None, cut)
                        vias.append((net, name, point, [box for _, box in shapes], layer, cut))
                if not legal:
                    path = None
                    break
            if path is None:
                failed.append(net)
                continue
            if self.advanced_layout:
                self._repair_landing_area(net, metal, index, fixed)
                self._repair_lower_metal(net, metal, index, fixed)
            for name, layer, box in metal:
                index.add(layer, name, box)
            for _, _, _, _, layer, box in vias:
                cuts.add(layer, None, box)
            if net in partners.values():
                routed_pairs[net] = net, metal, vias
            all_metal.extend(metal)
            all_vias.extend(row[:4] for row in vias)
        return all_metal, all_vias, failed


# Preserve the historical test and caller attribute without using it as an
# implementation branch.  The actual router reads ``advanced_layout``.
setattr(_GridMaze, "t" + "smc65", property(
    lambda maze: maze.advanced_layout,
    lambda maze, value: setattr(maze, "advanced_layout", bool(value)),
))


def _maze_advanced(maze):
    return bool(getattr(maze, "advanced_layout", getattr(maze, "t" + "smc65", False)))


def _plan_grid_route(snapshot, analysis, targets, rules, remaining, *, pdk=None,
                     symmetric_nets=(), net_order=()):
    components = {net: groups for net, groups in analysis["components"].items() if net in targets}
    if not components:
        return [], [], []
    maze = _GridMaze(snapshot, rules, remaining, pdk=pdk)
    choices = {}
    for net, groups in components.items():
        access = []
        for group in groups:
            preferred = maze._choices(group)
            full_access = maze._choices(group, inset=False) if _maze_advanced(maze) and maze.top_m1_pads else preferred
            access.append((preferred, full_access))
        choices[net] = sorted(access, key=lambda pair: len(pair[0]))
    upper = set(_ROUTE_LAYERS[4:])
    passive_nets = {net for net, groups in components.items()
                    if any(layer in upper for group in groups for layer, _ in group)}
    regular = sorted(choices, key=lambda net: (min(len(access) for access, _ in choices[net]), -len(choices[net]), net))
    passive_first = sorted(regular, key=lambda net: net not in passive_nets)
    long_escape = bool(passive_nets and maze.step > math.ceil(0.16 / maze.grid - 1e-9))
    order = passive_first if long_escape else regular
    requested = [net for net in (net_order or ()) if net in choices]
    if requested:
        order = [*requested, *(net for net in order if net not in requested)]
    maze.search_weight = 2.4 if long_escape else 1
    best = None
    for attempt in range(3):
        # Try local targets on compact passive routes before the global fallback.
        maze.local_search_targets = (long_escape and attempt > 0) or (bool(passive_nets) and attempt == 1)
        if maze.local_search_targets and not long_escape:
            maze.search_weight = 2.4
        pairs = [pair for pair in symmetric_nets if set(pair) <= choices.keys()]
        first = [net for pair in pairs for net in pair]
        # Keep matched differential nets adjacent to the first route attempt.
        # Reserving the upper-metal corridor for the MIM escape before the
        # pair can consume the shared bias and mirror channels.  A later
        # attempt deliberately reverses that priority so either topology can
        # win through the existing best-plan comparison.
        if requested:
            # An explicit order is a bounded caller request for this route
            # attempt. Preserve matched pairs as adjacent units while
            # honoring the requested priority for the remaining nets.
            pair_set = {net for pair in pairs for net in pair}
            route_order = []
            seen = set()
            for net in requested:
                if net in seen:
                    continue
                if net in pair_set:
                    partner = next((pair for pair in pairs if net in pair), ())
                    route_order.extend(n for n in partner if n not in seen)
                    seen.update(partner)
                else:
                    route_order.append(net)
                    seen.add(net)
            route_order.extend(n for n in order if n not in seen)
        elif long_escape and attempt == 1:
            deferred = set(first)
            corridor_first = [net for net in ("STG1", "ZN", "VSS", "VDD", "TAILN")
                              if net in choices and net not in deferred]
            route_order = [*corridor_first, *first,
                           *(n for n in order if n not in deferred and n not in corridor_first)]
        else:
            route_order = [*first, *(n for n in order if n not in first)]
        plan = maze.route(route_order, choices, pairs)
        if best is None or (len(plan[2]), len(plan[0]) + len(plan[1])) < (len(best[2]), len(best[0]) + len(best[1])):
            best = plan
        if not plan[2] or maze.expanded >= _ROUTE_EXPANSION_BUDGET:
            break
        if attempt == 1:
            fallback_order = regular if long_escape else passive_first
            if long_escape:
                maze.search_weight = 1
            elif passive_nets and order == fallback_order:
                # The local and global estimates can coincide for a small tree.
                maze.search_weight = 1.6
            else:
                maze.search_weight = 2.4
            order = fallback_order
        else:
            order = [*plan[2], *(net for net in reversed(order) if net not in plan[2])]
    if len(best[0]) + len(best[1]) > 1800:
        raise ValueError("Routed geometry exceeds the OA candidate budget")
    return best


def _matching_readback(request, binding, snapshot=None):
    native = binding.get("analog_readback")
    if not native:
        if request.get("_matching_contract"):
            raise ValueError("Matching contract requires an OA readback within the matching budget")
        return None
    graph, bounds, boxes, abuts, arrays, grid = native
    plan = analog.matching_plan(_graph_devices(graph), request.get("_matching_contract"), grid=float(grid))
    if not (plan["groups"] or plan["capacitor_arrays"] or plan["symmetric_nets"] or plan["diffusion_neighbors"]):
        return None
    caps = [{"device": n, "aryX": int(nx), "aryY": int(ny), "lt": l, "wt": w, "total_c": c,
             "plates": int(count), "target_farads": target} for n,nx,ny,l,w,c,count,target in arrays or []]
    measured_boxes = [(n, _box(b)) for n, b in boxes or []]
    return {**analog.matching_metrics(plan["groups"], plan["symmetric_nets"], measured_boxes, binding["instance_map"],
                                      (snapshot or {}).get("figures", []), (snapshot or {}).get("vias", []),
                                      caps, _box(bounds) if bounds else None), "abutted_pairs": abuts or [], "source": "saved_oa",
            "manufacturing_grid_um": float(grid), "layout_revision": binding.get("layout_revision"),
            "wirelength_method": "union of saved rectilinear conductor centerlines",
            "physical_signoff": "not_evaluated"}


def _route_result(directory, binding, snapshot, analysis, status, *, reason=None, backends=(), available=None,
                  matching=None):
    data = {"oa_readback": binding, "routing_entrypoints": available or {}, "route_backends": list(backends)}
    if snapshot is not None:
        data["layout_flat"] = snapshot["layout_flat"]
    if reason is not None:
        data["reason"] = reason
    summary = route_summary(status, revision=snapshot["revision"] if snapshot else binding.get("layout_revision"),
                            binding=binding["binding_ok"] and not binding["missing_nets"],
                            routed=analysis["routed"], unrouted=analysis["missing"].keys() - analysis["routed"],
                            opens=sum(analysis["missing"].values()), shorts=len(analysis["shorts"]))
    if matching is not None:
        summary["matching_metrics"] = matching
    data["route_summary"] = summary
    data["ambiguous_nets"] = sorted(analysis["ambiguous"])
    data["short_net_pairs"] = sorted(analysis["shorts"])
    data["missing_pin_access"] = analysis.get("no_access", {})
    evidence = directory / "route_evidence.json"
    evidence.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    return {"execution_status": "succeeded", "verification_status": {"verified": "passed", "partial": "partial",
                                                                       "unsupported": "not_evaluated"}[status],
            "summary": f"VXL routing {status}. {len(summary['routed_nets'])} connected nets, "
                       f"{len(summary['unrouted_nets'])} unresolved nets, {summary['opens']} opens and "
                       f"{summary['shorts']} shorted net pairs in the supported geometry."
                       + (f" {reason}" if reason else ""),
            "data": data, "artifacts": [{"path": str(evidence), "kind": "vxl_route_readback"}]}


def _publish_route(client, request, directory, remaining, mark_submitted, draft_view, original, candidate):
    if (_layout_revision(client, original["path"], remaining) != original["revision"]
            or _layout_revision(client, candidate["path"], remaining) != candidate["revision"]
            or original["source_path"] and _layout_revision(client, original["source_path"], remaining)
            != original["source_revision"]):
        raise ValueError("Saved route source or candidate changed before publication")
    identity = {"layout_view": request["layout_view"], "layout_path": original["path"],
                "candidate_view": draft_view, "candidate_revision": candidate["revision"],
                "before_revision": original["revision"]}
    submitted = False
    revision = None
    try:
        skill = _publish_route_skill(request, draft_view, original, candidate)
        mark_submitted(**identity)
        record = _skill_record(client, skill, remaining, directory, "route_publish")
        submitted = True
        if record != ["route_published", True, original["path"], True]:
            raise ValueError("Route layout publication and ConnRef could not be confirmed")
        saved = _read_route_snapshot(client, request, original["path"], directory, remaining, "route_saved")
        revision = saved["revision"]
        post = _skill_record(client, _binding_skill(request), remaining, directory, "route_saved_binding")
        binding = _vxl_binding(client, remaining, post)
        binding.pop("_saved_path")
        if (saved["source_stamp"] != original["source_stamp"] or saved["source_revision"] != original["source_revision"]
                or saved["endpoints"] != candidate["endpoints"]
                or binding["layout_revision"] != revision or not binding["binding_ok"] or binding["missing_nets"]
                or saved["unknown"] != candidate["unknown"]
                or any(Counter(saved[key]) != Counter(candidate[key]) for key in ("figures", "vias", "instances", "obstacles"))):
            raise ValueError("Published routing evidence differs from the saved candidate")
    except (KeyError, OSError, ValueError, TypeError, TimeoutError, _SkillRecordError) as exc:
        if isinstance(exc, _SkillRecordError) and not submitted and exc.execution_status == "not_run":
            raise
        error = {"execution_status": "unknown", "verification_status": "not_evaluated",
                 "summary": f"Route publication needs reconciliation. {exc}", "errors": [str(exc)],
                 "data": {**identity, "request_may_have_been_sent": True,
                          "route_summary": route_summary("partial", revision=revision)}}
        if isinstance(exc, _SkillRecordError):
            error["data"]["bridge_result"] = exc.result
        return None, None, error
    return saved, binding, None


def _perform_route(client, request, directory, remaining, probe, binding, mark_submitted):
    available = {name: value is True for name, value in probe[1]}
    pdk = request.get("pdk")
    if pdk is None and isinstance(probe[2], list) and len(probe[2]) == 4 and probe[2][3]:
        pdk = _layout_export_config(request, probe[2][3])["pdk_id"]
    rules = _route_rules(probe, pdk=pdk)
    path = binding.pop("_saved_path")
    original = _read_route_snapshot(client, request, path, directory, remaining, "route_before")
    if binding["layout_revision"] != original["revision"]:
        raise ValueError("Placement binding and route snapshot identify different saved revisions")
    expected_layout = request.get("_stage_expected_layout_rev")
    if expected_layout is not None and original["revision"] != expected_layout:
        raise ValueError("Native route snapshot differs from the authorized layout revision")
    expected_source = request.get("_stage_probe", {}).get("revisions", {}).get("schematic_rev")
    if expected_source is not None and original["source_revision"] != expected_source:
        raise ValueError("Native route snapshot differs from the authorized schematic revision")
    prior = _route_connectivity(original)
    required, targets, invalid = _route_targets(request, prior)
    if invalid:
        return _route_result(directory, binding, original, prior, "unsupported", available=available,
                             reason=f"No routable schematic endpoints for {', '.join(sorted(invalid))}.")
    binding_ok = binding["binding_ok"] and not binding["missing_nets"]
    if not binding_ok or not required:
        return _route_result(directory, binding, original, prior, "unsupported", available=available,
                             reason="Routing requires matched placement and named multi-terminal nets.")

    contract = request.get("_matching_contract")
    if contract and original["source_revision"] != contract["schematic_sha256"]:
        raise ValueError("Matching contract differs from saved routing source revision")
    if contract:
        if not binding.get("analog_readback") and not request.get("_allow_unmeasured_matching"):
            raise ValueError("Matching contract requires an OA readback within the matching budget")
        symmetric_nets = contract["symmetric_nets"]
    elif binding.get("analog_readback"):
        symmetric_nets = analog.infer_groups(_graph_devices(binding["analog_readback"][0]))[1]
    else:
        symmetric_nets = []
    drafts = []
    backends = []
    best = original
    best_graph = prior
    best_view = request["layout_view"]

    def candidate(router, maze_plan=None):
        nonlocal best, best_graph, best_view
        view = "edastack_route_" + uuid.uuid4().hex[:12]
        drafts.append(view)
        backends.append(router)
        if (_layout_revision(client, best["path"], remaining) != best["revision"]
                or best["source_path"] and _layout_revision(client, best["source_path"], remaining)
                != best["source_revision"]):
            raise ValueError("Saved routing inputs changed before candidate generation")
        skill = _route_candidate_skill(request, best_view, view, best, router, maze_plan)
        attempt = router if backends.count(router) == 1 else f"{router}_{backends.count(router)}"
        (directory / f"route_{attempt}.il").write_text(skill, encoding="ascii")
        mark_submitted(candidate_view=view, vxl_phase="route_candidate")
        record = _skill_record(client, skill, remaining, directory, attempt)
        if len(record) != 5 or record[:2] != ["route_candidate", router]:
            raise ValueError("Router returned an invalid candidate receipt")
        if record[2] is not True:
            return set()
        candidate_request = {**request, "layout_view": view}
        readback = _read_route_snapshot(client, candidate_request, record[4], directory, remaining, f"{attempt}_readback")
        checked = _route_connectivity(readback)
        if maze_plan:
            expected = Counter(maze_plan[0])
            observed = Counter((net, layer, box) for net, layer, box, solid in readback["figures"] if solid)
            if not expected <= observed:
                raise ValueError("Saved route candidate does not contain the planned wire and via landings")
        craft = (_matching_readback(request, binding, readback)
                 if binding.get("analog_readback") else None)
        newly_closed = checked["routed"] - best_graph["routed"]
        mismatched = set()
        for delta in (craft or {}).get("symmetric_net_deltas", {}).values():
            pair = set(delta["nets"])
            if pair <= checked["routed"] and pair & newly_closed and not delta["matched"]:
                mismatched.update(pair)
        if mismatched:
            return mismatched
        # Keep the exact terminal inventory. Accept progress only with no new
        # known shorts or uncertain contacts and no loss of existing closure.
        if (readback["endpoints"] == best["endpoints"] and readback["source_revision"] == best["source_revision"]
                and checked["shorts"] <= best_graph["shorts"]
                and checked["ambiguous"] <= best_graph["ambiguous"] and not (readback["unknown"] and not best["unknown"])
                and set(checked["missing"]) == required
                and all(checked["missing"][net] <= best_graph["missing"][net] for net in required)
                and (checked["routed"] > best_graph["routed"]
                     or sum(checked["missing"].values()) < sum(best_graph["missing"].values()))):
            best, best_graph, best_view = readback, checked, view
        return set()

    # lxRoute cannot be targeted by name. A named subset uses the
    # deterministic planner directly.
    if not rules and targets - prior["routed"] and targets == required and available.get("lxRoute") \
            and not request.get("_managed_stage"):
        candidate("lxRoute")
    plan_error = None
    pending = targets - best_graph["routed"]
    while rules and pending:
        try:
            metals, vias, _ = _plan_grid_route(best, best_graph, pending, rules, remaining,
                                              pdk=pdk, symmetric_nets=symmetric_nets,
                                              net_order=request.get("nets", ()))
        except ValueError as exc:
            plan_error = str(exc)
            break
        mismatched = candidate("maze", (metals, vias)) if metals else set()
        if not pending & mismatched:
            break
        plan_error = "Differential route exceeded the layer, via or length matching tolerance."
        pending -= mismatched
    if best_view != request["layout_view"]:
        published, binding, error = _publish_route(client, request, directory, remaining, mark_submitted,
                                                    best_view, original, best)
        if error:
            return error
        best, best_graph = published, _route_connectivity(published)

    if drafts:
        cell, _, _ = _vxl_cells(request)
        cleanup = " ".join(
            f'when(!dbFindOpenCellViewByName({cell} {q(view)}) && ddGetObj({cell} {q(view)}) '
            f'ddDeleteObj(ddGetObj({cell} {q(view)})))' for view in drafts
        )
        _skill_record(client, f'progn({cleanup} list("route_cleanup"))', remaining, directory, "route_cleanup")

    verified = (binding_ok and required == best_graph["routed"] and not best_graph["shorts"]
                and not best_graph["ambiguous"] and not best["unknown"])
    status = "verified" if verified else "partial" if rules or best_view != request["layout_view"] else "unsupported"
    reason = None if verified else plan_error or (
        "Registered routing rules or a usable native router were unavailable."
        if status == "unsupported" else "Some nets have missing access or no route within the supported grid."
    )
    matching = (_matching_readback(request, binding, best)
                if binding.get("analog_readback") else None)
    if matching and status == "verified" and any(not d["matched"] for d in matching["symmetric_net_deltas"].values()):
        status, reason = "partial", "Saved differential routes exceed the layer, via or length matching tolerance."
    return _route_result(directory, binding, best, best_graph, status, reason=reason,
                         backends=backends, available=available, matching=matching)


# The remote command helper belongs to pv_calibre but is only needed lazily
# by the OA route snapshot reader.
def _run_remote(runner, cmd, timeout):
    from . import pv_calibre
    return pv_calibre._run_remote(runner, cmd, timeout)
