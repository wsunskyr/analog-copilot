"""Read-only Virtuoso context tree for the paths imported ViraStack skills query.

ViraStack's own context provider is closed; this is an independent subset built
from documented SKILL (hi*, ge*, db*, mae*, asi*, axl*, lx*, cph*, ead*). Each
path is a fixed read-only SKILL template; caller values are only ever inserted
as quoted string or integer literals. Results are serialised to JSON inside
Virtuoso so that arrays, objects, numbers and booleans keep their types.

Covered: hi.window.*, cellviews.*, vse.schematic.*, layout.cellview.*,
vfp.layout.cellview.*, vxl.*, ead.*, maestro.sessions*, maestro.setup.*.
Not covered (advanced flows): maestro.debug, maestro.gui, maestro.polo,
maestro.calcVal, adexl.*.
"""
import json
import math
import posixpath
import re

from .contracts import Observation, ToolDefinition

LIMIT = 500  # items per list before truncation


def saved_cell_skill(cell, *, cdf=False, current=False):
    """Inspect one exact saved cellview and close only a DB handle we opened."""
    from .virtuoso_adapter import _quote

    lib, name, view = (_quote(cell[key]) for key in ("lib", "cell", "view"))
    names = f"{lib} {name} {view}"
    cdf_skill = (
        'when(obj base=cdfGetBaseCellCDF(obj) '
        'when(base params=mapcar(lambda((p) list(p~>name p~>type p~>defValue p~>prompt p~>choices)) base~>parameters)))'
        if cdf else ""
    )
    current_skill = "active=car(errset(geGetEditCellView()))" if current else ""
    return f'''let((obj viewObj tech cv opened active counts box conn file base params ports state)
      obj=ddGetObj({lib} {name})
      viewObj=ddGetObj({names})
      tech=when(ddGetObj({lib}) car(errset(techGetTechLibName(ddGetObj({lib})))))
      {cdf_skill}
      {current_skill}
      state=if(viewObj then "unavailable" else "missing")
      when(viewObj
        cv=dbFindOpenCellViewByName({names})
        unwindProtect(progn(
          unless(cv cv=car(errset(dbOpenCellViewByType({names} nil "r"))) opened=cv)
          when(cv
            if(cv~>modifiedButNotSaved then state="unsaved_edits" else
              state="saved"
              counts=list(length(cv~>instances) length(cv~>nets) length(cv~>terminals) length(cv~>shapes)
                          if(cv~>cellViewType=="maskLayout" then length(cv~>vias) else 0))
              box=when(cv~>bBox
                mapcar(lambda((pt) list(xCoord(pt) yCoord(pt))) cv~>bBox))
              ports=mapcar(lambda((tm) list(tm~>name tm~>direction)) cv~>terminals)
              when(cv~>cellViewType=="maskLayout" && isCallable('lxGetConnRef)
                conn=car(errset(lxGetConnRef(cv))))
              file=ddGetObj({names} cond((cv~>cellViewType=="schematic" "sch.oa")
                                        (cv~>cellViewType=="schematicSymbol" "symbol.oa")
                                        (cv~>cellViewType=="maskLayout" "layout.oa")
                                        (t "master.tag")))))
        ) when(opened dbClose(opened))))
      list(list({names}) state when(viewObj t) when(obj obj~>views~>name) tech
           when(active list(active~>libName active~>cellName active~>viewName))
           counts box when(conn list(nth(1 conn) nth(2 conn) nth(3 conn))) when(file file~>readPath) params ports))'''


def parse_saved_cell(record, expected_cell):
    keys = ("lib", "cell", "view")
    target = [expected_cell[key] for key in keys]
    if not isinstance(record, list) or len(record) != 12 or record[0] != target:
        raise ValueError("Malformed or mismatched exact cell identity")
    _, state, exists, views, tech, active, counts, box, conn, path, params, ports = record
    if (state not in {"saved", "unsaved_edits", "unavailable", "missing"}
            or exists not in (None, True) or (exists is True) != (state != "missing")
            or (state == "saved") != (counts is not None)):
        raise ValueError("Malformed saved cell state")
    if views is not None and (not isinstance(views, list) or any(not isinstance(v, str) for v in views)):
        raise ValueError("Malformed available views")
    for names in (active, conn):
        if names is not None and (not isinstance(names, list) or len(names) != 3
                                  or any(not isinstance(name, str) for name in names)):
            raise ValueError("Malformed cellview identity")
    count_keys = ("instances", "nets", "terminals", "shapes", "vias")
    if counts is not None and (not isinstance(counts, list) or len(counts) != len(count_keys)
                               or any(not re.fullmatch(r"[0-9]+", str(count)) for count in counts)):
        raise ValueError("Malformed saved counts")
    if box is not None:
        if (not isinstance(box, list) or len(box) != 2
                or any(not isinstance(point, list) or len(point) != 2 for point in box)):
            raise ValueError("Malformed saved bounding box")
        box = [[float(coord) for coord in point] for point in box]
        if not all(math.isfinite(coord) for point in box for coord in point):
            raise ValueError("Non-finite saved bounding box")
    if params is not None and (not isinstance(params, list) or any(
            not isinstance(row, list) or len(row) != 5 or not isinstance(row[0], str) for row in params)):
        raise ValueError("Malformed base CDF definitions")
    if ports is not None and (not isinstance(ports, list) or any(
            not isinstance(row, list) or len(row) != 2 or not isinstance(row[0], str) for row in ports)):
        raise ValueError("Malformed saved terminal definitions")
    cdf_keys = ("name", "type", "default", "prompt", "choices")
    return {
        "cell": expected_cell, "exists": exists is True, "found": exists is True,
        "available_views": sorted(views or []), "technology": tech, "saved_state": state,
        "scope": "direct_saved_cellview",
        "current_cell": dict(zip(keys, active)) if active else None, "current_matches": active == target,
        "counts": dict(zip(count_keys, map(int, counts))) if counts is not None else None,
        "bBox": box, "conn_ref": dict(zip(keys, conn)) if conn else None, "saved_oa_path": path,
        "cdf_parameters": [dict(zip(cdf_keys, row)) for row in params or []],
        "terminals": [{"name": name, "direction": direction} for name, direction in ports or []],
    }

# SKILL helpers, defined on every call (cheap, and no state left to drift).
PRELUDE = r'''
procedure(EdaCtx_str(s)
  let((pieces ch)
    for(i 1 strlen(s)
      ch = substring(s i 1)
      pieces = cons(cond((equal(ch "\"") "\\\"") (equal(ch "\\") "\\\\") (equal(ch "\n") "\\n") (equal(ch "\t") "\\t") (equal(ch "\r") "\\r") (t ch)) pieces))
    strcat("\"" if(pieces buildString(reverse(pieces) "") "") "\"")))
procedure(EdaCtx_key(k)
  cond((stringp(k) k) (symbolp(k) get_pname(k)) (t sprintf(nil "%L" k))))
procedure(EdaCtx_json(x d)
  cond(
    (null(x) "null")
    (eq(x t) "true")
    (eq(x 'EdaFalse) "false")
    (stringp(x) EdaCtx_str(x))
    (integerp(x) sprintf(nil "%d" x))
    (floatp(x) sprintf(nil "%.12g" x))
    (symbolp(x) EdaCtx_str(get_pname(x)))
    (greaterp(d 10) EdaCtx_str(sprintf(nil "%L" x)))
    (and(listp(x) eq(car(x) 'EdaObj)) EdaCtx_obj(cdr(x) d))
    (and(listp(x) eq(car(x) 'EdaArr)) EdaCtx_arr(cdr(x) d))
    (listp(x) EdaCtx_arr(x d))
    (t EdaCtx_str(sprintf(nil "%L" x)))))
procedure(EdaCtx_obj(kv d)
  let((pieces)
    while(kv
      pieces = cons(strcat(EdaCtx_str(EdaCtx_key(car(kv))) ":" EdaCtx_json(cadr(kv) plus(d 1))) pieces)
      kv = cddr(kv))
    strcat("{" if(pieces buildString(reverse(pieces) ",") "") "}")))
procedure(EdaCtx_arr(items d)
  let((pieces)
    pieces = mapcar(lambda((e) EdaCtx_json(e plus(d 1))) items)
    strcat("[" if(pieces buildString(pieces ",") "") "]")))
procedure(EdaCtx_bool(x) if(x t 'EdaFalse))
procedure(EdaCtx_take(l)
  let((out (n 0))
    while(l && lessp(n %(limit)d) out = cons(car(l) out) l = cdr(l) n = plus(n 1))
    list(cons('EdaArr reverse(out)) EdaCtx_bool(l))))
procedure(EdaCtx_list(l f)
  let((r) r = EdaCtx_take(l)
    list('EdaObj "items" cons('EdaArr mapcar(f cdr(car(r)))) "count" length(l) "truncated" cadr(r))))
procedure(EdaCtx_pairs(l)
  cons('EdaObj foreach(mapcan p l list(car(p) cadr(p)))))
procedure(EdaCtx_win(id)
  cond(
    (null(id) hiGetCurrentWindow())
    (integerp(id) car(errset(window(id))))
    (stringp(id) car(errset(window(atoi(car(last(parseString(id ":"))))))))
    (t nil)))
procedure(EdaCtx_cvInfo(cv)
  when(cv list('EdaObj "cvId" sprintf(nil "%L" cv) "lib" cv~>libName "cell" cv~>cellName "view" cv~>viewName
                "viewType" cv~>cellViewType "mode" cv~>mode "modified" EdaCtx_bool(cv~>modifiedButNotSaved))))
procedure(EdaCtx_winInfo(w)
  when(w list('EdaObj "windowId" sprintf(nil "%L" w) "windowNumber" w~>windowNum
                "windowName" car(errset(hiGetWindowName(w))) "appName" car(errset(hiGetAppType(w)))
                "state" car(errset(hiGetWindowState(w)))
                "cellView" EdaCtx_cvInfo(car(errset(geGetWindowCellView(w))))
                "maestroSession" car(errset(axlGetWindowSession(w))))))
procedure(EdaCtx_findCv(cvId viewType)
  let((cv)
    if(cvId then
      cv = car(setof(c dbGetOpenCellViews() sprintf(nil "%L" c) == cvId))
    else
      cv = car(errset(geGetWindowCellView(hiGetCurrentWindow())))
      unless(cv && cv~>cellViewType == viewType
        cv = car(setof(c mapcar(lambda((w) car(errset(geGetWindowCellView(w)))) hiGetWindowList())
                       c && c~>cellViewType == viewType))))
    cv))
procedure(EdaCtx_noCv(viewType)
  list('EdaObj "error" sprintf(nil "No open %s cellview matches; pass cvId from cellviews or hi.window.list.info" viewType)
       "openCellViews" cons('EdaArr mapcar('EdaCtx_cvInfo dbGetOpenCellViews()))))
procedure(EdaCtx_session(name)
  let((all) all = car(errset(maeGetSessions()))
    cond((and(name member(name all)) name) (name nil) (onep(length(all)) car(all)) (t nil))))
procedure(EdaCtx_noSession(name)
  list('EdaObj "error" if(name sprintf(nil "No open Maestro session named %s" name)
                           "sessionName is required when zero or several Maestro sessions are open")
       "sessions" cons('EdaArr car(errset(maeGetSessions())))))
procedure(EdaCtx_tests(s test)
  if(test list(test) car(errset(maeGetSetup(?typeName "tests" ?session s)))))
procedure(EdaCtx_obj1(o field) car(errset(get(o field))))
procedure(EdaCtx_termInfo(i term)
  let((fig it)
    fig = car(errset(car(car(term~>pins)~>figs)))
    it = car(setof(x i~>instTerms x~>name == term~>name))
    list('EdaObj "name" term~>name "direction" term~>direction "net" when(it it~>net~>name)
         "point" when(fig dbTransformPoint(centerBox(fig~>bBox) i~>transform)))))
procedure(EdaCtx_instInfo(i)
  list('EdaObj "name" i~>name "lib" i~>libName "cell" i~>cellName "view" i~>viewName
       "origin" i~>xy "orient" i~>orient
       "terminals" cons('EdaArr mapcar(lambda((term) EdaCtx_termInfo(i term)) car(errset(i~>master~>terminals))))))
'''.replace("%(limit)d", str(LIMIT))

WINDOW = {"w_windowId": "Window id such as \"window:2\", from hi.window.list"}
CV = {"cvId": "Open cellview id such as \"db:0x1a2b3c\", from cellviews or hi.window.list.info; default: the current window's cellview"}
SESSION = {"sessionName": "Maestro session from maestro.sessions; optional when exactly one session is open"}
TEST = {**SESSION, "testName": "Test name from maestro.setup.tests; default: every test"}


def _schematic(child):
    return f'''let((cv) cv = EdaCtx_findCv(P_cvId "schematic")
  if(!cv then EdaCtx_noCv("schematic") else {child}))'''


def _layout(child):
    return f'''let((cv) cv = EdaCtx_findCv(P_cvId "maskLayout")
  if(!cv then EdaCtx_noCv("maskLayout") else {child}))'''


def _maestro(child):
    return f'''let((s) s = EdaCtx_session(P_sessionName)
  if(!s then EdaCtx_noSession(P_sessionName) else {child}))'''


SEL = '''EdaCtx_list(geGetSelSet(cv) lambda((o) list('EdaObj "objType" o~>objType "name" or(o~>name o~>net~>name)
        "layer" o~>layerName "purpose" o~>purpose "bBox" o~>bBox)))'''
LAYOUT_SUMMARY = '''append(EdaCtx_cvInfo(cv) list("instanceCount" length(cv~>instances) "shapeCount" length(cv~>shapes)
        "netCount" length(cv~>nets) "terminalCount" length(cv~>terminals) "bBox" cv~>bBox))'''
TEST_ROW = '''lambda((tn) let((ts) ts = car(errset(maeGetTestSession(tn ?session s)))
        list('EdaObj "testName" tn "enabled" EdaCtx_bool(member(tn car(errset(maeGetSetup(?typeName "tests" ?enabled t ?session s)))))
             "lib" car(errset(asiGetDesignLibName(ts))) "cell" car(errset(asiGetDesignCellName(ts)))
             "view" car(errset(asiGetDesignViewName(ts)))
             "enabledAnalyses" cons('EdaArr car(errset(maeGetEnabledAnalysis(tn ?session s)))))))'''

PROVIDERS = {
    "hi.window.list": ("Every open window with id, number, name, application type, displayed cellview and Maestro session.", {},
        'EdaCtx_list(hiGetWindowList() \'EdaCtx_winInfo)'),
    "hi.window.list.info": ("One window's id, name, application type (appName), state, displayed cellview and Maestro session; every window when w_windowId is omitted.", WINDOW,
        'if(P_w_windowId then or(EdaCtx_winInfo(EdaCtx_win(P_w_windowId)) list(\'EdaObj "error" "No such window")) else EdaCtx_list(hiGetWindowList() \'EdaCtx_winInfo))'),
    "hi.window.currentWindow": ("The current window, in the hi.window.list.info shape.", {},
        'EdaCtx_winInfo(hiGetCurrentWindow())'),
    "hi.window.appType": ("Application type of a window (default: current window).", WINDOW,
        'let((w) w = EdaCtx_win(P_w_windowId) list(\'EdaObj "windowId" sprintf(nil "%L" w) "appType" car(errset(hiGetAppType(w)))))'),
    "cellviews": ("Every open cellview (any view type) with cvId, lib/cell/view, mode and unsaved-change flag.", {},
        'EdaCtx_list(dbGetOpenCellViews() \'EdaCtx_cvInfo)'),
    "cellviews.schematic": ("Open schematic cellviews.", {},
        'EdaCtx_list(setof(c dbGetOpenCellViews() c~>cellViewType == "schematic") \'EdaCtx_cvInfo)'),
    "cellviews.layout": ("Open layout (maskLayout) cellviews.", {},
        'EdaCtx_list(setof(c dbGetOpenCellViews() c~>cellViewType == "maskLayout") \'EdaCtx_cvInfo)'),
    "vse.schematic.cellview": ("Schematic identity plus instance, net and terminal counts.", CV,
        _schematic('append(EdaCtx_cvInfo(cv) list("instanceCount" length(cv~>instances) "netCount" length(cv~>nets) "terminalCount" length(cv~>terminals)))')),
    "vse.schematic.cellview.instances": ("Schematic instances with master lib/cell/view, origin, orientation, and per terminal "
                                         "the connected net and the absolute pin centre in user units (wire endpoints for schCreateWire).", CV,
        _schematic('EdaCtx_list(cv~>instances \'EdaCtx_instInfo)')),
    "vse.schematic.cellview.nets": ("Schematic nets.", CV,
        _schematic('EdaCtx_list(cv~>nets lambda((n) list(\'EdaObj "name" n~>name "isGlobal" EdaCtx_bool(n~>isGlobal) "numBits" n~>numBits)))')),
    "vse.schematic.cellview.terminals": ("Schematic terminals with direction.", CV,
        _schematic('EdaCtx_list(cv~>terminals lambda((x) list(\'EdaObj "name" x~>name "direction" x~>direction)))')),
    "vse.schematic.cellview.selectedObjects": ("Selected objects in the schematic.", CV, _schematic(SEL)),
    "layout.cellview": ("Layout identity plus instance, shape, net and terminal counts and bounding box.", CV, _layout(LAYOUT_SUMMARY)),
    "layout.cellview.selectedObjects": ("Selected layout objects with layer, purpose and bounding box.", CV, _layout(SEL)),
    "vfp.layout.cellview": ("Same as layout.cellview (floorplanning view of the layout).", CV, _layout(LAYOUT_SUMMARY)),
    "vfp.layout.cellview.selectedObjects": ("Same as layout.cellview.selectedObjects.", CV, _layout(SEL)),
    "vfp.layout.cellview.pins": ("Layout terminals with direction and pin count.", CV,
        _layout('EdaCtx_list(cv~>terminals lambda((x) list(\'EdaObj "name" x~>name "direction" x~>direction "pinCount" length(x~>pins))))')),
    "vfp.layout.cellview.nets": ("Layout nets.", CV,
        _layout('EdaCtx_list(cv~>nets lambda((n) list(\'EdaObj "name" n~>name "isGlobal" EdaCtx_bool(n~>isGlobal))))')),
    "maestro.sessions": ("Open Maestro (ADE Explorer/Assembler) sessions with setup cellview, run mode, window number and tests; windowNumber narrows to that window's session.", {"windowNumber": "Window number of a Maestro window"},
        '''let((all) all = car(errset(maeGetSessions()))
  when(P_windowNumber all = setof(s all car(errset(axlGetWindowSession(window(P_windowNumber)))) == s))
  EdaCtx_list(all lambda((s) list('EdaObj "sessionName" s "setupLibrary" car(errset(maeGetSetupLibrary(?session s)))
      "runMode" car(errset(maeGetCurrentRunMode(?session s))) "windowNumber" car(errset(axlGetSessionWindowNumber(s)))
      "tests" cons('EdaArr car(errset(maeGetSetup(?typeName "tests" ?session s))))))))'''),
    "maestro.setup": ("Session overview: tests (enabled flags), corners, global variables.", SESSION,
        _maestro('''list('EdaObj "sessionName" s
      "tests" cons('EdaArr car(errset(maeGetSetup(?typeName "tests" ?session s))))
      "enabledTests" cons('EdaArr car(errset(maeGetSetup(?typeName "tests" ?enabled t ?session s))))
      "corners" cons('EdaArr car(errset(maeGetSetup(?typeName "corners" ?session s))))
      "enabledCorners" cons('EdaArr car(errset(maeGetSetup(?typeName "corners" ?enabled t ?session s))))
      "variables" cons('EdaArr car(errset(maeGetSetup(?typeName "variables" ?session s)))))''')),
    "maestro.setup.tests": ("Tests with enabled flag, design lib/cell/view and enabled analyses.", SESSION,
        _maestro(f'EdaCtx_list(EdaCtx_tests(s nil) {TEST_ROW})')),
    "maestro.setup.tests.test.analyses": ("Enabled analyses and their non-empty options, per test.", TEST,
        _maestro('''EdaCtx_list(EdaCtx_tests(s P_testName) lambda((tn) list('EdaObj "testName" tn "analyses"
      cons('EdaArr mapcar(lambda((a) list('EdaObj "name" a "options" EdaCtx_pairs(car(errset(maeGetAnalysis(tn a ?session s))))))
                          car(errset(maeGetEnabledAnalysis(tn ?session s))))))))''')),
    "maestro.setup.tests.test.vars": ("Global design variables with their global value and the test-level value, per test.", TEST,
        _maestro('''let((names) names = car(errset(maeGetSetup(?typeName "variables" ?session s)))
  EdaCtx_list(EdaCtx_tests(s P_testName) lambda((tn) list('EdaObj "testName" tn "vars"
      cons('EdaArr mapcar(lambda((v) list('EdaObj "name" v "globalValue" car(errset(maeGetVar(v ?session s)))
                                         "testValue" car(errset(maeGetVar(v ?typeName "test" ?typeValue tn ?session s)))))
                          names))))))''')),
    "maestro.setup.tests.test.outputs": ("Outputs (name, expression, signal, type) per test.", TEST,
        _maestro('''EdaCtx_list(EdaCtx_tests(s P_testName) lambda((tn) list('EdaObj "testName" tn "outputs"
      cons('EdaArr mapcar(lambda((o) list('EdaObj "name" EdaCtx_obj1(o 'name) "expression" EdaCtx_obj1(o 'expression)
                                         "signal" EdaCtx_obj1(o 'signal) "type" EdaCtx_obj1(o 'type)))
                          car(errset(maeGetTestOutputs(tn ?session s))))))))''')),
    "maestro.setup.tests.test.simulatoroptions": ("Non-empty simulator options per test.", TEST,
        _maestro('''EdaCtx_list(EdaCtx_tests(s P_testName) lambda((tn) list('EdaObj "testName" tn
      "options" EdaCtx_pairs(car(errset(maeGetSimOption(tn ?session s)))))))''')),
    "maestro.setup.tests.test.environmentoptions": ("Non-empty environment options per test.", TEST,
        _maestro('''EdaCtx_list(EdaCtx_tests(s P_testName) lambda((tn) list('EdaObj "testName" tn
      "options" EdaCtx_pairs(car(errset(maeGetEnvOption(tn ?session s)))))))''')),
    "maestro.setup.corners": ("Corners (Nominal included) with enabled flags; enabled true/false filters.", {**SESSION, "enabled": "true, false or \"all\" (default)"},
        _maestro('''let((all on) all = car(errset(maeGetSetup(?typeName "corners" ?session s)))
  on = car(errset(maeGetSetup(?typeName "corners" ?enabled t ?session s)))
  when(P_enabled == "true" all = on)
  when(P_enabled == "false" all = setof(c all !member(c on)))
  EdaCtx_list(all lambda((c) list('EdaObj "name" c "enabled" EdaCtx_bool(member(c on))))))''')),
    "vse.schematic.window": ("Open schematic window info (windowId, windowNumber, windowName, appName, cellView).", {},
        '''let((w cv)
  w = hiGetCurrentWindow()
  cv = when(w car(errset(geGetWindowCellView(w))))
  unless(cv && cv~>cellViewType == "schematic"
    w = car(setof(win hiGetWindowList()
                  let((c) c = car(errset(geGetWindowCellView(win))) c && c~>cellViewType == "schematic"))))
  if(w then EdaCtx_winInfo(w) else list('EdaObj "error" "No open schematic window found")))'''),
    "vxl.sessions": ("Active Layout XL (VXL/EXL/MXL) sessions with cphId, bound schematic and bound layout cellviews.", {},
        '''if(!or(isCallable('lxGetSchematic) isCallable('cphGetAllOpenConfigs)) then
  list('EdaObj "available" 'EdaFalse "items" cons('EdaArr nil) "count" 0 "truncated" 'EdaFalse)
else
  let((rows)
    foreach(cv dbGetOpenCellViews()
      when(cv~>cellViewType == "maskLayout"
        let((sch cph)
          sch = when(isCallable('lxGetSchematic) car(errset(lxGetSchematic(cv))))
          cph = when(isCallable('cphGetLayoutXLConfig) car(errset(cphGetLayoutXLConfig(cv))))
          when(or(sch cph)
            rows = cons(list('EdaObj
              "cphId" when(cph sprintf(nil "%L" cph))
              "_skillRef" when(cph sprintf(nil "%L" cph))
              "schematic" when(sch append(EdaCtx_cvInfo(sch) list("_skillRef" sprintf(nil "%L" sch) "libName" sch~>libName "cellName" sch~>cellName "viewName" sch~>viewName)))
              "layouts" list('EdaArr append(EdaCtx_cvInfo(cv) list("_skillRef" sprintf(nil "%L" cv) "libName" cv~>libName "cellName" cv~>cellName "viewName" cv~>viewName)))
            ) rows)))))
    EdaCtx_list(reverse(rows) lambda((r) r))))'''),
    "vxl.info": ("Layout XL status summary (available, isLayoutXL, appName, windowId, cellView, schematic).", CV,
        '''let((cv w app isXL sch avail)
  avail = or(isCallable('lxGetSchematic) isCallable('cphGetAllOpenConfigs))
  cv = EdaCtx_findCv(P_cvId "maskLayout")
  w = hiGetCurrentWindow()
  app = when(w car(errset(hiGetAppType(w))))
  isXL = or(equal(app "Virtuoso XL") equal(app "VLS-EXL") equal(app "VLS-MXL"))
  sch = when(and(cv isCallable('lxGetSchematic)) car(errset(lxGetSchematic(cv))))
  list('EdaObj "available" EdaCtx_bool(avail) "isLayoutXL" EdaCtx_bool(or(isXL sch))
       "appName" app "windowId" when(w sprintf(nil "%L" w))
       "cellView" EdaCtx_cvInfo(cv) "schematic" EdaCtx_cvInfo(sch)))'''),
    "maestro.sessions.session.sdb": ("Maestro session setup database handle (_skillRef) for axlGetHistory/axlGetHistoryEntry.", SESSION,
        _maestro('''let((avail sdb)
  avail = isCallable('axlGetMainSetupDB)
  sdb = when(avail car(errset(axlGetMainSetupDB(s))))
  list('EdaObj "sessionName" s "available" EdaCtx_bool(avail)
       "sdb" when(sdb sprintf(nil "%L" sdb)) "_skillRef" when(sdb sprintf(nil "%L" sdb))))''')),
    "maestro.sessions.session.lcv": ("Maestro session setup library, cell and view names.", SESSION,
        _maestro('''let((sdb lib cell view)
  sdb = when(isCallable('axlGetMainSetupDB) car(errset(axlGetMainSetupDB(s))))
  lib = when(isCallable('axlGetSessionLibName) car(errset(axlGetSessionLibName(or(sdb s)))))
  cell = when(isCallable('axlGetSessionCellName) car(errset(axlGetSessionCellName(or(sdb s)))))
  view = when(isCallable('axlGetSessionViewName) car(errset(axlGetSessionViewName(or(sdb s)))))
  list('EdaObj "sessionName" s "lib" lib "cell" cell "view" view
       "libName" lib "cellName" cell "viewName" view))''')),
    "maestro.sessions.session.parameters": ("Maestro design parameters with their configured values.", SESSION,
        _maestro('''let((names)
  names = car(errset(maeGetSetup(?typeName "parameters" ?session s)))
  EdaCtx_list(names lambda((p) list('EdaObj "name" p
    "value" when(isCallable('maeGetParameter) car(errset(maeGetParameter(p ?session s))))))))''')),
    "maestro.sessions.session.historyentry": ("Maestro history entry paths (runlogPath, rdbPath, msgDB, resultsDir).",
        {**SESSION, "historyName": "History entry name from axlGetHistory; defaults to current history when omitted"},
        _maestro('''let((sdb hn h rdb runlog msgdb rdir)
  sdb = when(isCallable('axlGetMainSetupDB) car(errset(axlGetMainSetupDB(s))))
  hn = or(P_historyName when(isCallable('axlGetCurrentHistory) car(errset(axlGetHistoryName(car(errset(axlGetCurrentHistory(s))))))))
  h = when(and(sdb hn isCallable('axlGetHistoryEntry)) car(errset(axlGetHistoryEntry(sdb hn))))
  if(!h then
    list('EdaObj "error" if(hn sprintf(nil "No Maestro history entry named %s" hn) "historyName is required when no current history exists")
         "sessionName" s)
  else
    rdir = when(isCallable('axlGetHistoryResultsDir) car(errset(axlGetHistoryResultsDir(h))))
    rdb = or(when(isCallable('axlGetHistoryResults) car(errset(axlGetHistoryResults(h))))
             when(isCallable('axlGetResultsLocation) car(errset(axlGetResultsLocation(h)))))
    runlog = or(car(errset(h~>runlog)) when(rdir strcat(rdir "/runlog")))
    msgdb = or(car(errset(h~>msgDB)) when(rdir strcat(rdir "/message.db")))
    list('EdaObj "sessionName" s "historyName" hn "historyRef" sprintf(nil "%L" h)
         "runlogPath" runlog "rdbPath" rdb "msgDB" msgdb "resultsDir" rdir)))''')),
    "maestro.setup.tests.test.tooloptions": ("Tool/simulator identity and options per test.", TEST,
        _maestro('''EdaCtx_list(EdaCtx_tests(s P_testName) lambda((tn) let((ts tool lib cell view simOpts envOpts)
  ts = car(errset(maeGetTestSession(tn ?session s)))
  tool = when(and(ts isCallable('asiGetTool)) car(errset(asiGetTool(ts))))
  lib = when(ts car(errset(asiGetDesignLibName(ts))))
  cell = when(ts car(errset(asiGetDesignCellName(ts))))
  view = when(ts car(errset(asiGetDesignViewName(ts))))
  simOpts = car(errset(maeGetSimOption(tn ?session s)))
  envOpts = car(errset(maeGetEnvOption(tn ?session s)))
  list('EdaObj "testName" tn "simulator" when(tool or(car(errset(tool~>name)) sprintf(nil "%L" tool)))
       "lib" lib "cell" cell "view" view
       "simulatorOptions" EdaCtx_pairs(simOpts) "environmentOptions" EdaCtx_pairs(envOpts)))))''')),
    "maestro.setup.tests.test.analyses.analysis": ("Analysis details (enabled flag and options) per test, including disabled analyses when analysisName is passed.",
        {**TEST, "analysisName": "Specific analysis name (e.g. tran, ac, dc); default: enabled analyses"},
        _maestro('''EdaCtx_list(EdaCtx_tests(s P_testName) lambda((tn) let((en names)
  en = car(errset(maeGetEnabledAnalysis(tn ?session s)))
  names = if(P_analysisName list(P_analysisName) en)
  list('EdaObj "testName" tn "analyses"
       cons('EdaArr mapcar(lambda((a) list('EdaObj "name" a "enabled" EdaCtx_bool(member(a en))
                                          "options" EdaCtx_pairs(car(errset(maeGetAnalysis(tn a ?session s))))))
                           names))))))''')),
    "maestro.setup.runplan.runs": ("Run plan entries with enabled flags for the Maestro session.", SESSION,
        _maestro('''let((avail runs enabled)
  avail = isCallable('maeGetRunPlan)
  runs = when(avail car(errset(maeGetRunPlan(?session s))))
  enabled = when(isCallable('maeGetEnabledRuns) car(errset(maeGetEnabledRuns(?session s))))
  list('EdaObj "sessionName" s "available" EdaCtx_bool(avail)
       "items" cons('EdaArr mapcar(lambda((r) list('EdaObj "name" r "enabled" EdaCtx_bool(member(r enabled)))) runs))
       "count" length(runs)))''')),
    "ead.workspace.info": ("EAD (Electrically Aware Design) Browser workspace status.", {},
        '''let((avail w swin asst active wsName appName)
  avail = or(isCallable('_eadAgentGetLoadedSetup) isCallable('eadExtractParasitics) isCallable('eadLoadSetup))
  w = hiGetCurrentWindow()
  appName = when(w car(errset(hiGetAppType(w))))
  if(!avail then
    list('EdaObj "available" 'EdaFalse "loaded" 'EdaFalse "active" 'EdaFalse "appName" appName "windowId" when(w sprintf(nil "%L" w)))
  else
    swin = when(w car(errset(hiGetSessionWindow(w))))
    asst = when(and(swin isCallable('deFindAssistant)) car(errset(deFindAssistant("EAD Browser" swin))))
    active = and(asst car(errset(hiIsWindowMapped(asst))))
    wsName = when(and(swin isCallable('deGetWorkspaceName)) car(errset(deGetWorkspaceName(swin))))
    list('EdaObj "available" 'EdaTrue "loaded" EdaCtx_bool(active) "active" EdaCtx_bool(active)
         "workspaceName" wsName "appName" appName "windowId" when(w sprintf(nil "%L" w)))))'''),
    "ead.setup.loaded": ("Loaded EAD extraction setup name and status.", {},
        '''let((avail setup setupName)
  avail = or(isCallable('_eadAgentGetLoadedSetup) isCallable('eadExtractParasitics) isCallable('eadLoadSetup))
  if(!avail then
    list('EdaObj "available" 'EdaFalse "loaded" 'EdaFalse "setupName" nil "filePath" nil)
  else
    setup = when(isCallable('_eadAgentGetLoadedSetup) car(errset(_eadAgentGetLoadedSetup())))
    setupName = cond((null(setup) nil) (stringp(setup) setup) (t sprintf(nil "%L" setup)))
    list('EdaObj "available" 'EdaTrue "loaded" EdaCtx_bool(setup) "setupName" setupName "filePath" nil)))'''),
    "ead.design.current": ("Current design open in EAD context.", {},
        '''let((avail w cv setup appName)
  avail = or(isCallable('_eadAgentGetLoadedSetup) isCallable('eadExtractParasitics) isCallable('eadLoadSetup))
  w = hiGetCurrentWindow()
  appName = when(w car(errset(hiGetAppType(w))))
  if(!avail then
    list('EdaObj "available" 'EdaFalse "loaded" 'EdaFalse "appName" appName)
  else
    cv = when(w car(errset(geGetWindowCellView(w))))
    setup = when(isCallable('_eadAgentGetLoadedSetup) car(errset(_eadAgentGetLoadedSetup())))
    list('EdaObj "available" 'EdaTrue "loaded" EdaCtx_bool(or(setup cv))
         "cellView" EdaCtx_cvInfo(cv) "lib" when(cv cv~>libName) "cell" when(cv cv~>cellName)
         "view" when(cv cv~>viewName) "appName" appName)))'''),
}
# Spelling used by one imported skill.
PROVIDERS["maestro.setup.tests.test.enviornmentoptions"] = PROVIDERS["maestro.setup.tests.test.environmentoptions"]
# Define the helpers once per Virtuoso session (and again only when they change):
# redefining them on every call writes "function ... redefined" lines into CDS.log.
PRELUDE_VERSION = __import__("hashlib").sha256(PRELUDE.encode()).hexdigest()[:16]
PRELUDE_ONCE = (f'unless(and(boundp(\'EdaCtx_version) EdaCtx_version == "{PRELUDE_VERSION}")\n'
                + PRELUDE + f'\nEdaCtx_version = "{PRELUDE_VERSION}")')
PARAMS = {"w_windowId", "cvId", "sessionName", "testName", "windowNumber", "enabled", "historyName", "analysisName"}
UNSUPPORTED = ("maestro.debug", "maestro.gui", "maestro.polo", "maestro.calcVal", "adexl.")


from .settings import configured_readonly_prefixes

FILE_LINES, FILE_BYTES = 400, 65536
WRITE_FILE_MAX_BYTES = 262144
READONLY_ROOTS = configured_readonly_prefixes()

READ_FILE = """let((p line (n 0) keep (k 0) out (m 0))
  p = infile(P_path)
  if(!p then list('EdaObj "error" "Cannot open the file for reading" "path" P_path) else
    while(and(or(!P_start lessp(n P_end)) gets(line p))
      n = plus(n 1)
      if(P_start then
        when(and(geqp(n P_start) leqp(n P_end)) keep = cons(line keep))
      else
        keep = cons(line keep) k = plus(k 1)
        when(greaterp(k plus(P_tail P_tail))
          out = nil m = 0
          while(lessp(m P_tail) out = cons(car(keep) out) keep = cdr(keep) m = plus(m 1))
          keep = reverse(out) k = P_tail)))
    close(p)
    when(!P_start
      out = nil m = 0
      while(and(keep lessp(m P_tail)) out = cons(car(keep) out) keep = cdr(keep) m = plus(m 1))
      keep = reverse(out))
    list('EdaObj "path" P_path "totalLines" if(P_start nil n) "startLine" or(P_start max(1 plus(n -149 -1 1)))
         "lines" cons('EdaArr reverse(keep)))))"""

GREP_FILE = """let((p rx line (n 0) hits (c 0))
  rx = car(errset(pcreCompile(P_pattern)))
  p = infile(P_path)
  cond(
    (!rx list('EdaObj "error" "Invalid PCRE pattern"))
    (!p list('EdaObj "error" "Cannot open the file for reading" "path" P_path))
    (t
      while(and(lessp(c P_max) gets(line p))
        n = plus(n 1)
        when(pcreExecute(rx line) hits = cons(list('EdaObj "line" n "text" line) hits) c = plus(c 1)))
      close(p)
      list('EdaObj "path" P_path "matches" cons('EdaArr reverse(hits)) "stoppedAtLimit" EdaCtx_bool(geqp(c P_max))))))"""

WRITE_FILE = """let((p)
  if(and(equal(P_action "write") !P_overwrite isFile(P_path)) then
    list('EdaObj "error" "File already exists and overwrite is false" "path" P_path)
  else
    p = outfile(P_path if(equal(P_action "append") "a" "w"))
    if(!p then
      list('EdaObj "error" "Cannot open the file for writing" "path" P_path)
    else
      fprintf(p "%s" P_content)
      close(p)
      list('EdaObj "path" P_path "action" P_action
           if(equal(P_action "append") "bytesAppended" "bytesWritten") strlen(P_content)))))"""


def _skill_content_literal(content):
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    raw = content.encode("utf-8")
    if len(raw) > WRITE_FILE_MAX_BYTES:
        raise ValueError(f"content must be at most {WRITE_FILE_MAX_BYTES} bytes")
    if "\x00" in content:
        raise ValueError("content must not contain NUL bytes")
    pieces = []
    for byte in raw:
        if byte == 0x5C:  # backslash
            pieces.append("\\\\")
        elif byte == 0x22:  # double quote
            pieces.append('\\"')
        elif byte == 0x0A:  # \n
            pieces.append("\\n")
        elif byte == 0x0D:  # \r
            pieces.append("\\r")
        elif byte == 0x09:  # \t
            pieces.append("\\t")
        elif 32 <= byte < 127:
            pieces.append(chr(byte))
        else:
            pieces.append(f"\\{byte:03o}")
    return '"' + "".join(pieces) + '"'


def _validate_write_path(path):
    parts = path.replace("\\", "/").split("/")
    if ".." in parts:
        raise ValueError("filePath must not contain '..' path segments")
    normalized = posixpath.normpath(path)
    for root in READONLY_ROOTS:
        if normalized == root or normalized.startswith(root + "/") or path.startswith(root):
            if normalized == root or normalized.startswith(root + "/"):
                raise ValueError(f"filePath cannot target read-only root {root}")


def file_skill(kind, args):
    """File access through the CIW; returns the same ("ok" json) record as context paths."""
    path = args.get("filePath")
    if not isinstance(path, str) or not path or len(path) > 1024 or any(not 32 <= ord(ch) < 127 for ch in path):
        raise ValueError("filePath must be a printable ASCII path of at most 1024 characters")
    binds = {"P_path": _skill_literal("filePath", path, limit=1024)}
    if kind == "read":
        start, end = args.get("startLine"), args.get("endLine")
        for value in (start, end):
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError("startLine and endLine must be positive integers")
        if end is not None and start is None:
            raise ValueError("endLine needs startLine; omit both for the last 150 lines")
        if start is not None:
            end = end if end is not None else start + 149
            if end < start or end - start + 1 > FILE_LINES:
                raise ValueError(f"Read at most {FILE_LINES} lines per call")
        binds.update(P_start=str(start) if start else "nil", P_end=str(end) if start else "nil", P_tail="150")
        body = READ_FILE
    elif kind == "grep":
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ValueError("pattern must be a nonempty PCRE string")
        limit = args.get("maxMatches", 50)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("maxMatches must be between 1 and 200")
        binds.update(P_pattern=_skill_literal("pattern", pattern, limit=500), P_max=str(limit))
        body = GREP_FILE
    elif kind == "write":
        _validate_write_path(path)
        action = args.get("action", "write")
        if action not in ("write", "append"):
            raise ValueError("action must be 'write' or 'append'")
        overwrite = args.get("overwrite", True)
        if not isinstance(overwrite, bool):
            raise ValueError("overwrite must be a boolean")
        content_lit = _skill_content_literal(args.get("content"))
        binds.update(
            P_content=content_lit,
            P_action=_skill_literal("action", action, limit=16),
            P_overwrite="t" if overwrite else "nil",
        )
        body = WRITE_FILE
    else:
        raise ValueError(f"Unsupported file_skill kind {kind!r}; expected 'read', 'grep', or 'write'")
    names = " ".join(binds)
    assigns = " ".join(f"{key} = {value}" for key, value in binds.items())
    return ("progn(" + PRELUDE_ONCE + f"\nlet(({names} r) {assigns}\n"
            f"  r = errset(let(() {body}))\n"
            '  list("ok" EdaCtx_json(if(r car(r) list(\'EdaObj "error" sprintf(nil "%L" errset.errset))) 0))))')


def bound_file_result(value):
    """Keep tool output bounded even when lines are long."""
    if isinstance(value, dict) and isinstance(value.get("lines"), list):
        kept, size = [], 0
        for line in value["lines"]:
            line = line.rstrip("\n")
            size += len(line)
            if size > FILE_BYTES:
                value["truncatedBytes"] = True
                break
            kept.append(line)
        value["lines"] = kept
    return value


def _skill_literal(name, value, limit=256):
    if name == "windowNumber":
        if type(value) is not int or value <= 0:
            raise ValueError("windowNumber must be a positive integer")
        return str(value)
    if name == "enabled":
        value = {True: "true", False: "false"}.get(value, value)
        if value not in ("true", "false", "all"):
            raise ValueError("enabled must be true, false or \"all\"")
    if not isinstance(value, str) or not value or len(value) > limit or any(not 32 <= ord(c) < 127 for c in value):
        raise ValueError(f"{name} must be a printable ASCII string of at most {limit} characters")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def validate(path, context):
    """Return (path, params) or raise ValueError naming what to do instead."""
    if isinstance(context, str):
        context = json.loads(context) if context.strip() else {}
    context = dict(context or {})
    if path not in PROVIDERS:
        if path.startswith(UNSUPPORTED):
            raise ValueError(f"{path} is not available in this harness (advanced flow); use virtuoso_skill_interpreter with documented SKILL")
        raise ValueError(f"Unknown context path {path!r}; call virtuoso_context_schema to list paths. Never invent paths.")
    allowed = set(PROVIDERS[path][1])
    unknown = set(context) - allowed
    if unknown:
        raise ValueError(f"{path} does not take {', '.join(sorted(unknown))}; it takes {', '.join(sorted(allowed)) or 'no parameters'}")
    return path, {key: _skill_literal(key, value) for key, value in context.items()}


def require_headless_context(path: str, params: dict) -> None:
    """Admit only database reads and explicit session/objects without a current window."""
    if path.startswith("cellviews"):
        return
    cellview_roots = ("vse.schematic.cellview", "layout.cellview", "vfp.layout.cellview")
    if params.get("cvId") and any(path == root or path.startswith(root + ".") for root in cellview_roots):
        return
    if path == "maestro.sessions" or path.startswith("maestro.setup") and params.get("sessionName"):
        return
    raise ValueError("Headless context requires an explicit cellview or Maestro session handle")


def build_skill(path, params):
    """One read-only SKILL program returning ("ok" json-text)."""
    names = sorted(PARAMS)
    bindings = " ".join(f"P_{name}" for name in names)
    assigns = " ".join(f"P_{name} = {params[name]}" for name in names if name in params)
    body = PROVIDERS[path][2]
    return ("progn(" + PRELUDE_ONCE + f"\nlet(({bindings} r) {assigns}\n"
            f"  r = errset(let(() {body}))\n"
            '  list("ok" EdaCtx_json(if(r car(r) list(\'EdaObj "error" sprintf(nil "%L" errset.errset))) 0))))')


_RECORD = re.compile(r'\(\s*"ok"\s+"((?:[^"\\]|\\.)*)"\s*\)\s*', re.S)
_ESCAPE = re.compile(r'\\([0-7]{1,3}|.)', re.S)
_SIMPLE = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "e": "\x1b"}


def _unescape(text):
    """SKILL printed-string escapes; octal bytes are Latin-1 (e.g. \\256 is the registered sign)."""
    def one(match):
        code = match.group(1)
        if code[0] in "01234567":
            return chr(int(code, 8))
        return _SIMPLE.get(code, code)
    return _ESCAPE.sub(one, text)


def parse(output):
    """Decode the ("ok" json-text) record printed by the CIW."""
    match = _RECORD.fullmatch(output.strip())
    if not match:
        raise ValueError("Context query did not return an ok record")
    return json.loads(_unescape(match.group(1)), strict=False)


def schema(prefix=""):
    rows = [{"path": path, "description": spec[0], "params": spec[1]}
            for path, spec in PROVIDERS.items() if path.startswith(prefix) and path != "maestro.setup.tests.test.enviornmentoptions"]
    return {"paths": rows, "unsupported_prefixes": list(UNSUPPORTED),
            "usage": "Pass params in additionalContext, copying values (cvId, sessionName, windowId) from earlier results."}


def build_tools(settings):
    def run(args, context):
        rows = schema(args.get("path", ""))
        if not rows["paths"]:
            return Observation(execution_status="failed", evidence_level="administrative",
                               summary=f"No context path starts with {args.get('path')!r}", data=schema(""))
        return Observation(summary=f"{len(rows['paths'])} context paths", data=rows, evidence_level="administrative")

    return [ToolDefinition("virtuoso_context_schema",
        "List virtuoso_context_query paths under a prefix (e.g. maestro, hi.window, vse) with their additionalContext parameters. "
        "Reads no Virtuoso state.",
        {"type": "object", "additionalProperties": False,
         "properties": {"path": {"type": "string", "maxLength": 200}}}, run, timeout_seconds=10, public=False)]
