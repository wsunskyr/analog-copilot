"""Generate a routable OA symbol from a saved Virtuoso schematic."""

from __future__ import annotations

from collections.abc import Mapping
from math import ceil, isfinite
from pathlib import Path
import re
from time import monotonic
from typing import Any
from uuid import uuid4

from jsonschema import Draft202012Validator

from . import schematic_draw as sd
from .contracts import Observation
from .virtuoso_vxl_pv import _SkillRecordError, _skill_record

_SIDES = ("left", "right", "top", "bottom")
_DIRECTIONS = {"input", "output", "inputOutput", "switch", "jumper", "tristate", "unused"}
_IDENTIFIER = {"type": "string", "pattern": "^[A-Za-z0-9_.-]{1,80}$"}
SYMBOL_GENERATE_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["lib", "cell"],
    "properties": {
        "lib": dict(_IDENTIFIER),
        "cell": dict(_IDENTIFIER),
        "schematic_view": {**_IDENTIFIER, "default": "schematic"},
        "symbol_view": {**_IDENTIFIER, "default": "symbol"},
        "replace": {"type": "boolean", "default": False},
        "pin_pitch_grid": {
            "type": "number", "exclusiveMinimum": 0,
            "description": "Minimum pin pitch in 0.0625-unit grid steps. The minimum is six steps.",
        },
        **{f"{side}_pins": {"type": "array", "uniqueItems": True, "items": {"type": "string", "minLength": 1}}
           for side in _SIDES},
        "profile": {"type": "string", "minLength": 1},
        "timeout_seconds": {"type": "number", "exclusiveMinimum": 0},
        "prior_job_id": {"type": "string", "minLength": 1},
    },
}
_VALIDATOR = Draft202012Validator(SYMBOL_GENERATE_SCHEMA)


def validate_symbol_generate(args: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(args, Mapping):
        raise ValueError("symbol generation arguments must be an object")
    request = dict(args)
    error = next(_VALIDATOR.iter_errors(request), None)
    if error is not None:
        raise ValueError(f"{error.json_path}: {error.message}")
    for field in ("lib", "cell", "schematic_view", "symbol_view"):
        if field in request and (request[field] in {".", ".."} or not re.fullmatch(_IDENTIFIER["pattern"], request[field])):
            raise ValueError(f"{field} must be a Virtuoso identifier")
    for field in ("pin_pitch_grid", "timeout_seconds"):
        if field in request:
            try:
                finite = isfinite(request[field])
            except OverflowError:
                finite = False
            if not finite:
                raise ValueError(f"{field} must be finite")
    overrides = [name for side in _SIDES for name in request.get(f"{side}_pins", ())]
    if any(not sd.valid_terminal_name(name) for name in overrides):
        raise ValueError("pin-side overrides must contain printable terminal names")
    if len(set(overrides)) != len(overrides):
        raise ValueError("Each terminal can appear in at most one pin-side override")
    for field, definition in SYMBOL_GENERATE_SCHEMA["properties"].items():
        if "default" in definition:
            request.setdefault(field, definition["default"])
    if request["schematic_view"] == request["symbol_view"]:
        raise ValueError("schematic_view and symbol_view must differ")
    return request


def _lcv(request, view):
    return " ".join(sd._q(value) for value in (request["lib"], request["cell"], view))


_TERM_FIELDS = '''mapcar(lambda((term)
    list(term~>name if(term~>direction then term~>direction else "inputOutput")
         if(term~>numBits then term~>numBits else 1))) cv~>terminals)'''


def _source_skill(request):
    source = _lcv(request, request["schematic_view"])
    target = _lcv(request, request["symbol_view"])
    reuse = request.get("_reuse_existing") and not request["replace"]
    read_source = f'list("ready" {_TERM_FIELDS} schGetPinOrder(cv))'
    if reuse:
        read_source = f'''if(existing then
          let((sourceContract sourceOrder sym)
            sourceContract={_TERM_FIELDS}
            sourceOrder=schGetPinOrder(cv)
            sym=dbOpenCellViewByType({target} "schematicSymbol" "r")
            if(sym then unwindProtect(
              let((cv) cv=sym
                if(cv~>modifiedButNotSaved then list("refused" "Save the existing symbol first.")
                  else list("existing" sourceContract sourceOrder {_TERM_FIELDS} schGetPinOrder(cv))))
              dbClose(sym))
              else list("refused" "Saved symbol could not be opened for verification.")))
          else {read_source})'''
    return f'''let((cv existing)
      existing=ddGetObj({target})
      when(existing ddReleaseObj(existing))
      cond(
        ({"nil" if request["replace"] or reuse else "existing"} list("refused" "Target symbol already exists. Set replace=true to regenerate it."))
        ({sd.open_edit_guard(target)} list("refused" "Target symbol has unsaved changes or is open for editing."))
        (t
          cv=dbOpenCellViewByType({source} "schematic" "r")
          if(cv then
            unwindProtect(
              if(cv~>modifiedButNotSaved then list("refused" "Save the source schematic first.")
                else {read_source})
              dbClose(cv))
            else list("refused" "Saved source schematic was not found.")))))'''


def _term_contract(rows):
    terms = {}
    for name, direction, width in rows or []:
        width_text = str(width)
        if (not sd.valid_terminal_name(name) or name in terms or direction not in _DIRECTIONS
                or not width_text.isascii() or not width_text.isdecimal() or int(width_text) < 1):
            raise ValueError(f"Invalid terminal contract for {name!r}")
        terms[name] = (direction, int(width_text))
    return terms


def _layout(request, terms, order):
    by_side = {side: list(request.get(f"{side}_pins", ())) for side in _SIDES}
    overridden = {name for names in by_side.values() for name in names}
    if unknown := overridden - terms.keys():
        raise ValueError("Pin-side overrides include unknown terminals: " + ", ".join(sorted(unknown)))
    for name in order:
        if name in overridden:
            continue
        base_name = name.split("<", 1)[0]
        if sd.SUPPLY_TOP.match(base_name):
            side = "top"
        elif sd.SUPPLY_BOTTOM.match(base_name):
            side = "bottom"
        else:
            side = "left" if terms[name][0] == "input" else "right"
        by_side[side].append(name)

    def text_width(names):
        return max((len(name) for name in names), default=0) * sd.GRID

    pitch = max(6, ceil(request.get("pin_pitch_grid", 6))) * sd.GRID
    column_pitch = max(pitch, text_width(by_side["top"] + by_side["bottom"]) + 2 * sd.GRID)
    width = text_width(by_side["left"]) + text_width(by_side["right"])
    width += text_width([request["cell"], "[@instanceName]"]) + 6 * sd.GRID
    return sd.symbol_geometry({"shape": request.get("_shape", "box"), "cell": request["cell"], "pitch": pitch,
                               "column_pitch": column_pitch, "min_width": width, **by_side})


def _bounds_skill(box):
    return f"list({sd._pt(box[0])} {sd._pt(box[1])})"


def _strings_skill(values):
    return "list(" + " ".join(sd._q(value) for value in values) + ")"


def _label_skill(at, choice, text, align, kind):
    return (f'unless(schCreateSymbolLabel(cv {sd._pt(at)} {sd._q(choice)} {sd._q(text)} '
            f'{sd._q(align)} "R0" "stick" {sd.GRID:g} {sd._q(kind)}) error("Cannot create symbol label"))')


def _stage_skill(request, stage, terms, order, geometry, *, order_expr=None):
    draft = _lcv(request, stage)
    outline = geometry["outline"]
    body_top = max(y for _, y in outline)
    body = (f'dbCreateRect(cv list("device" "drawing") {_bounds_skill((outline[0], outline[2]))})'
            if len(outline) == 4 else
            f'dbCreatePolygon(cv list("device" "drawing") list({" ".join(map(sd._pt, outline))}))')
    decorations = " ".join(f'unless(dbCreateLine(cv list("device" "drawing") list({sd._pt(a)} {sd._pt(b)})) '
                           'error("Cannot create symbol decoration"))' for a, b in geometry["lines"])
    pin_masters = {"input": "ipin", "output": "opin", "tristate": "opin"}
    by_side = {"left": "R180", "right": "R0", "up": "R90", "down": "R270"}
    input_sides = {"left": "R0", "right": "R180", "up": "R270", "down": "R90"}
    pins, labels = [], []
    for name, xy, edge, side, at, justify in geometry["pins"]:
        direction = terms[name][0]
        master = pin_masters.get(direction, "iopin")
        orient = (input_sides if direction == "input" else by_side)[side]
        pins.append(f'''offset=dbTransformPoint(offsets[{sd._q(master)}] list(list(0 0) {sd._q(orient)} 1.0))
          origin=list({xy[0]:.12g}-xCoord(offset) {xy[1]:.12g}-yCoord(offset))
          unless(schCreateSymbolPin(cv masters[{sd._q(master)}] {sd._q(name)} {sd._q(direction)}
                                   origin {sd._q(orient)}) error("Cannot create symbol pin"))
          unless(dbCreateLine(cv list("device" "drawing") list({sd._pt(xy)} {sd._pt(edge)}))
            error("Cannot create symbol pin lead"))''')
        labels.append(_label_skill(at, "pin name", name, justify, "normalLabel"))
    master_names = sorted({pin_masters.get(direction, "iopin") for direction, _ in terms.values()})
    cell_at = geometry["cell_at"]
    instance_at = (cell_at[0], body_top - 3 * sd.GRID) if len(outline) == 4 else geometry["name_at"]
    order_expr = order_expr or _strings_skill(order)
    contracts = " ".join(f'list({sd._q(name)} {sd._q(terms[name][0])} {terms[name][1]} {sd._pt(xy)})'
                         for name, xy, *_ in geometry["pins"])
    return f'''let((cv geometry masters offsets m offset origin saved result readback row contact)
      geometry={sd.symbol_geometry_reader_skill()}
      masters=makeTable('pinMasters nil)
      offsets=makeTable('pinOffsets nil)
      if(ddGetObj({draft}) then list("refused" "Symbol draft view name already exists")
      else unwindProtect(
        progn(
          foreach(name {_strings_skill(master_names)}
            m=dbOpenCellViewByType("basic" name "symbol" nil "r")
            unless(m error("Cannot open basic pin master"))
            masters[name]=m
            offsets[name]=cadr(car(cadr(funcall(geometry m))))
            unless(offsets[name] error("Basic pin master has no contact figure")))
          cv=dbOpenCellViewByType({draft} "schematicSymbol" "w")
          unless(cv error("Cannot open symbol draft"))
          unless({body}
            error("Cannot create symbol body"))
          unless(dbCreateRect(cv list("instance" "drawing") {_bounds_skill(geometry["box"])})
            error("Cannot create symbol selection box"))
          {" ".join(pins)}
          {decorations}
          foreach(shape cv~>shapes
            when(shape~>objType=="label" && shape~>layerName=="pin" && shape~>purpose=="label"
              dbDeleteObject(shape)))
          {" ".join(labels)}
          {_label_skill(instance_at, "instance label", "[@instanceName]", "centerCenter", "NLPLabel")}
          {_label_skill(cell_at, "logical label", "[@partName]", "centerCenter", "NLPLabel")}
          cv~>portOrder={order_expr}
          cv~>termOrder={order_expr}
          unless(schSymbolToPinList({draft}) error("Cannot read a pin list from the draft symbol"))
          readback=funcall(geometry cv)
          unless(length(cadr(readback))=={len(terms)} && equal(schGetPinOrder(cv) {order_expr})
            error("Draft symbol has different terminals or pin order"))
          foreach(pin list({contracts})
            row=assoc(car(pin) cadr(readback))
            contact=cadr(row)
            unless(row && nth(4 row) && contact && equal(caddr(row) cadr(pin)) &&
                   or(nth(5 row) 1)==caddr(pin) &&
                   abs(xCoord(contact)-xCoord(cadddr(pin)))<{sd.EPS:g} &&
                   abs(yCoord(contact)-yCoord(cadddr(pin)))<{sd.EPS:g}
              error("Draft symbol pin does not have the required contract: %L" car(pin))))
          saved=dbSave(cv)
          unless(saved error("Cannot save symbol draft"))
          result=list(funcall(geometry cv) schGetPinOrder(cv))
          list("staged" car(result) cadr(result) sprintf(nil "%L" result)))
        progn(
          foreach(name {_strings_skill(master_names)} when(masters[name] dbClose(masters[name])))
          when(cv
            if(saved then unless(dbClose(cv) error("Cannot close symbol draft")) else dbPurge(cv)))))))'''


def _publish_skill(request, stage, backup, terms, source_order, staged_signature, *,
                   order_expr=None, signature_expr=None):
    source = _lcv(request, request["schematic_view"])
    view = request["symbol_view"]
    target, draft, recovery = (_lcv(request, name) for name in (view, stage, backup))
    expected = "list(" + " ".join(f"list({sd._q(name)} {sd._q(d)} {w})" for name, (d, w) in terms.items()) + ")"
    order = order_expr or (_strings_skill(source_order) if source_order else "nil")
    signature = signature_expr or sd._q(staged_signature)
    refuse = "nil" if request["replace"] else "replacing"
    return f'''let((cv stageCv targetCv backupCv geometry staged existing original
                   replacing backupReady installing copied result failure rollback uncertain cleanup)
      geometry={sd.symbol_geometry_reader_skill()}
      existing=ddGetObj({target})
      replacing=if(existing then t else nil)
      when(existing ddReleaseObj(existing))
      cond(
        ({refuse} list("refused" "Target symbol already exists."))
        ({sd.open_edit_guard(target)} list("refused" "Target symbol has unsaved changes or is open for editing."))
        (t
          unwindProtect(
            progn(
              result=errset(progn(
                cv=dbOpenCellViewByType({source} "schematic" "r")
                unless(cv && !cv~>modifiedButNotSaved error("Source schematic is unavailable or has unsaved edits"))
                original={_TERM_FIELDS}
                unless(length(original)==length({expected}) && equal(schGetPinOrder(cv) {order})
                  error("Source schematic pin contract changed"))
                foreach(pin {expected} unless(member(pin original) error("Source schematic pin contract changed")))
                unless(dbClose(cv) error("Cannot close source schematic"))
                cv=nil
                stageCv=dbOpenCellViewByType({draft} "schematicSymbol" "r")
                unless(stageCv && !stageCv~>modifiedButNotSaved error("Cannot reopen saved symbol draft"))
                staged=list(funcall(geometry stageCv) schGetPinOrder(stageCv))
                unless(equal(sprintf(nil "%L" staged) {signature})
                  error("Saved symbol draft changed after verification"))
                when(replacing
                  when(ddGetObj({recovery}) error("Backup view already exists"))
                  targetCv=dbOpenCellViewByType({target} "schematicSymbol" "r")
                  unless(targetCv error("Cannot open existing symbol for backup"))
                  backupCv=dbCopyCellView(targetCv {recovery} nil nil nil)
                  unless(backupCv error("Cannot back up existing symbol"))
                  backupReady=t
                  unless(dbClose(backupCv) error("Cannot close symbol backup"))
                  backupCv=nil
                  unless(dbClose(targetCv) error("Cannot close existing symbol"))
                  targetCv=nil)
                installing=t
                targetCv=dbCopyCellView(stageCv {target} nil nil replacing)
                unless(targetCv error("Cannot publish symbol draft"))
                copied=t
                unless(dbClose(targetCv) error("Cannot close published symbol"))
                targetCv=dbOpenCellViewByType({target} "schematicSymbol" "r")
                unless(targetCv && !targetCv~>modifiedButNotSaved &&
                       equal(staged list(funcall(geometry targetCv) schGetPinOrder(targetCv)))
                  error("Published symbol differs from the checked draft"))
                list("published" if(replacing then "replaced" else "created") car(staged) cadr(staged))) nil)
              unless(result failure=sprintf(nil "%L" errset.errset)))
            progn(
              foreach(openCv list(cv targetCv backupCv stageCv)
                when(openCv
                  unless(car(errset(dbClose(openCv) nil)) cleanup=cons("Cannot close symbol transaction view" cleanup))))
              when(!result && installing
                if(replacing && backupReady then
                  rollback=errset(progn(
                    backupCv=dbOpenCellViewByType({recovery} "schematicSymbol" "r")
                    unless(backupCv error("Cannot reopen symbol backup"))
                    unwindProtect(
                      progn(
                        targetCv=dbCopyCellView(backupCv {target} nil nil t)
                        unless(targetCv error("Cannot restore the original symbol"))
                        dbClose(targetCv))
                      dbClose(backupCv))) nil)
                  unless(car(rollback)
                    uncertain=t
                    cleanup=cons("Cannot restore symbol. Backup retained as {backup}." cleanup))
                else
                  existing=ddGetObj({target})
                  when(existing && (!copied || !car(errset(ddDeleteObj(existing) nil)))
                    uncertain=t
                    cleanup=cons("Unverified target symbol requires inspection" cleanup))))
              when(backupReady && (result || !installing || car(rollback))
                existing=ddGetObj({recovery})
                when(existing && !car(errset(ddDeleteObj(existing) nil))
                  cleanup=cons("Cannot remove symbol backup {backup}." cleanup)))))
          if(result then append(car(result) list(reverse(cleanup)))
            else list(if(uncertain then "unknown" else "failed") failure reverse(cleanup))))))'''


def _discard_skill(request, stage):
    return (f'let((obj) obj=ddGetObj({_lcv(request, stage)}) '
            'list(if(obj then ddDeleteObj(obj) else t)))')


def _check_view(request, terms, order, layout, record, actual_order):
    bbox, rows, body, text, source = record
    actual = _term_contract((row[0], row[2] or "inputOutput", row[5] or 1) for row in rows)
    if actual != terms or actual_order != order:
        raise ValueError("Native symbol terminal names, directions, widths or order differ from the source")
    identity = f'{request["lib"]}/{request["cell"]}/{request["symbol_view"]}'
    master = sd.parse_masters([[request["lib"], request["cell"], bbox, rows, body, text, source,
                                request["symbol_view"]]])[identity]
    if master["bbox"] is None or master["body"] is None:
        raise ValueError("Native symbol has no body or placement bounds")
    expected = {name: (point, side) for name, point, _, side, _, _ in layout["pins"]}
    pins = []
    for name in order:
        xy, side = expected[name]
        contact, actual_xy = master["contacts"].get(name), master["terms"][name]
        if (not contact or actual_xy is None or any(abs(a - b) > sd.EPS for a, b in zip(actual_xy, xy))
                or master["sides"].get(name) != side):
            raise ValueError(f"Native pin {name!r} does not have the planned contact and exit")
        direction, width = terms[name]
        pins.append({"name": name, "direction": direction, "width": width, "side": side, "xy": actual_xy})

    nets = {name: f"PIN_{i}" for i, name in enumerate(order)}
    draw = sd.validate({"devices": [{"name": "I0", "master": identity, "row": 0, "col": 0, "nets": nets}], "pins": []})
    plan = sd.plan_schematic(draw, {identity: master})
    if plan.notes:
        raise ValueError("Native symbol is not routable: " + "; ".join(plan.notes))
    return {"pins": pins, "bbox": master["bbox"], "pin_order": order}


def _inline_request(lib, cell, spec, directions, replace):
    request = validate_symbol_generate({"lib": lib, "cell": cell, "replace": replace,
                                        **{f"{side}_pins": spec[side] for side in _SIDES}})
    terms = {}
    for name, direction in directions.items():
        bus = re.search(r"<(\d+):(\d+)>$", name)
        width = abs(int(bus[1]) - int(bus[2])) + 1 if bus else 1
        terms[name] = (direction, width)
    return {**request, "_shape": spec["shape"], "_expected_terms": terms}


def perform_inline_symbol(client, request, directory, timeout):
    """Build the requested symbol from the saved schematic's confirmed pin contract."""
    directions = {pin["name"]: pin["direction"] for pin in request["pins"]}
    inline = _inline_request(request["lib"], request["cell"], request["symbol"], directions, request["replace"])
    return perform_symbol_generate(client, inline, directory, timeout)


def inline_symbol_skill(lib, cell, spec, directions):
    """Compatibility for the legacy single-call draw adapter."""
    request = _inline_request(lib, cell, spec, directions, True)
    terms = request["_expected_terms"]
    order = sorted(terms)
    layout = _layout(request, terms, order)
    stage = f"edastack_symbol_{uuid4().hex}"
    backup = f"edastack_symbol_backup_{uuid4().hex}"
    build = _stage_skill(request, stage, terms, order, layout, order_expr="pinOrder")
    publish = _publish_skill(request, stage, backup, terms, None, "", order_expr="sourceOrder", signature_expr="sig")
    return f'''let((source sourceOrder pinOrder staged sig published retainDraft)
      source={_source_skill(request)}
      unless(car(source)=="ready" error("Cannot read source pin contract: %L" source))
      sourceOrder=caddr(source)
      pinOrder=or(sourceOrder {_strings_skill(order)})
      unless(length(pinOrder)=={len(terms)} && length(cadr(source))=={len(terms)}
        error("Source schematic does not match the requested pins"))
      when(ddGetObj({_lcv(request, stage)}) error("Symbol draft name already exists"))
      unwindProtect(
        progn(
          staged={build}
          unless(car(staged)=="staged" error("Cannot stage symbol: %L" staged))
          sig=cadddr(staged)
          retainDraft=t
          published={publish}
          retainDraft=car(published)=="unknown"
          unless(car(published)=="published" error("Cannot publish symbol: %L" published))
          let((schCv schCk schCvMarkers mtxt)
            schCv=dbOpenCellViewByType({_lcv(request, request["schematic_view"])} "schematic" "a")
            when(schCv
              unwindProtect(
                progn(
                  schCk=schCheck(schCv)
                  unless(schCk && car(schCk)==0
                    error("Published schematic failed post-symbol schCheck: %L" schCk))
                  foreach(mk schCv~>markers
                    mtxt=or(mk~>msg mk~>shortMsg)
                    when(stringp(mtxt) && rexMatchp("not found in" mtxt) && (rexMatchp("Terminal" mtxt) || rexMatchp("Pin" mtxt))
                      schCvMarkers=cons(mtxt schCvMarkers)))
                  when(schCvMarkers
                    error("Published schematic/symbol pin mismatch in post-symbol schCheck: %L" reverse(schCvMarkers)))
                  unless(dbSave(schCv) error("Cannot save post-symbol checked schematic")))
                dbClose(schCv))))
          list(t {len(terms)}))
        unless(retainDraft {_discard_skill(request, stage)})))'''


def perform_symbol_generate(client: Any, request: Mapping[str, Any], directory: Path, timeout: float) -> Observation:
    """Validate the native draft, install it, then read back the saved symbol."""
    deadline = monotonic() + timeout

    def remaining():
        budget = deadline - monotonic()
        if budget <= 0:
            raise TimeoutError("Symbol generation deadline elapsed")
        return budget

    identity = f'{request["lib"]}/{request["cell"]}/{request["symbol_view"]}'
    data = {key: request[key] for key in ("lib", "cell", "schematic_view", "symbol_view")}
    result = Observation(summary="", evidence_level="native", data={**data, "saved": False})
    stage = f"edastack_symbol_{uuid4().hex}"
    backup = f"edastack_symbol_backup_{uuid4().hex}"
    step = "source"
    draft_may_exist = False
    try:
        status, *fields = _skill_record(client, _source_skill(request), remaining, directory, "symbol-source")
        if status == "refused":
            result.execution_status, result.summary = "not_run", fields[0]
            return result
        if status not in {"ready", "existing"} or len(fields) != (4 if status == "existing" else 2):
            raise ValueError("Invalid source schematic readback")
        rows, source_order, *existing = fields
        terms = _term_contract(rows)
        if request.get("_expected_terms", terms) != terms:
            raise ValueError("Native schematic terminal names, directions or widths differ from the draw request")
        order = source_order or sorted(terms)
        if not terms or not isinstance(order, list) or len(order) != len(terms) or set(order) != terms.keys():
            raise ValueError("Saved schematic needs a nonempty, complete terminal order")
        if status == "existing":
            if not request.get("_reuse_existing") or request["replace"]:
                raise ValueError("Unexpected existing symbol readback")
            symbol_rows, symbol_order = existing
            if (_term_contract(symbol_rows) != terms or source_order and source_order != symbol_order
                    or symbol_order not in (None, []) and (not isinstance(symbol_order, list)
                        or len(symbol_order) != len(terms) or set(symbol_order) != terms.keys())):
                result.execution_status = "not_run"
                result.summary = f"Existing {identity} does not match the saved schematic terminal contract"
                return result
            result.summary = f"Reused {identity} with the verified saved schematic terminal contract"
            result.verification_status = "passed"
            result.data.update(action="reused", saved=True, pin_order=symbol_order or order)
            return result
        layout = _layout(request, terms, order)
        step = "draft"
        skill = _stage_skill(request, stage, terms, order, layout)
        draft_may_exist = True
        status, *fields = _skill_record(client, skill, remaining, directory, "symbol-draft")
        if status == "refused":
            draft_may_exist = False
            result.execution_status, result.summary = "not_run", fields[0]
            return result
        if status != "staged":
            raise ValueError("Invalid symbol draft readback")
        record, found_order, signature = fields
        if not isinstance(signature, str) or not signature:
            raise ValueError("Native symbol draft lacks its geometry signature")
        decoded = _check_view(request, terms, order, layout, record, found_order)
        step = "publish"
        status, *fields = _skill_record(client, _publish_skill(request, stage, backup, terms, source_order, signature),
                                        remaining, directory, "symbol-publish")
        step = "readback"
        if status == "published":
            action, record, found_order, warnings = fields
            if action not in {"created", "replaced"} or _check_view(request, terms, order, layout, record, found_order) != decoded:
                raise ValueError("Saved symbol readback differs from the validated draft")
            result.summary = f"Saved {identity} with {len(terms)} routable terminals"
            result.verification_status = "passed"
            result.data.update(decoded, action=action, saved=True, warnings=warnings or [])
        elif status in {"refused", "failed", "unknown"}:
            reason = fields[0]
            result.execution_status = "not_run" if status == "refused" else status
            result.summary = f"Symbol {identity}: {reason}"
            result.errors = [] if status == "refused" else [reason, *(fields[1] or [])]
            if status == "unknown":
                result.data.update(saved=None, recovery_view=backup)
        else:
            raise ValueError("Invalid symbol publication readback")
    except (_SkillRecordError, ValueError, TypeError, IndexError, OverflowError, OSError) as exc:
        execution = exc.execution_status if isinstance(exc, _SkillRecordError) else "failed"
        if step in {"publish", "readback"} and execution != "not_run" and not isinstance(exc, TimeoutError):
            # Publication is definitive only when its transaction returns a
            # structured result. An outer error can follow the native copy.
            execution = "unknown"
        result.execution_status = execution
        result.summary = f"Symbol {identity} {step}: {exc}"
        result.errors = [str(exc)]
        if execution == "unknown" and step in {"publish", "readback"}:
            result.data.update(saved=None, recovery_view=backup)
    finally:
        if draft_may_exist and result.execution_status != "unknown":
            try:
                if _skill_record(client, _discard_skill(request, stage), remaining, directory, "symbol-cleanup") != [True]:
                    raise ValueError("Virtuoso did not confirm deletion")
            except (_SkillRecordError, ValueError, TimeoutError) as exc:
                warning = f"Could not confirm cleanup of symbol draft {stage}: {exc}"
                result.data.setdefault("warnings", []).append(warning)
                result.data["draft_view"] = stage
        elif draft_may_exist:
            result.data["draft_view"] = stage
    return result
