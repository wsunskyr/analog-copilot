"""Read saved OA views in an ephemeral display and render verified geometry on the workstation."""
from __future__ import annotations

import hashlib
import io
import json
import math
from pathlib import Path
import re
import shlex
import struct
import uuid

from .contracts import Observation
from .native_contracts import artifact_ref, read_artifact, read_json_artifact

VIEWS = ("schematic", "symbol", "layout")
VIEW_SCHEMA = {
    "type": "object", "required": ["lib", "cell"], "additionalProperties": False,
    "properties": {
        **{k: {"type": "string", "pattern": r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}$"} for k in ("lib", "cell")},
        "views": {"type": "array", "items": {"enum": list(VIEWS)}, "uniqueItems": True, "minItems": 1,
                  "maxItems": 3, "default": list(VIEWS)},
        "profile": {"type": "string", "minLength": 1},
        "width": {"type": "integer", "minimum": 1600, "maximum": 4096, "default": 1600},
        "height": {"type": "integer", "minimum": 480, "maximum": 4096, "default": 1200},
    },
}


def validate_capture(args):
    from jsonschema import validate, ValidationError
    try:
        validate(args, VIEW_SCHEMA)
    except ValidationError as exc:
        raise ValueError(exc.message) from exc
    return {**{"width": 1600, "height": 1200, "views": list(VIEWS)}, **args}


# Use the same native geometry reader for the saved schematic publication and GUI-independent views.
_GEOMETRY = r"""
procedure(esCaptureVisit(cv xf depth)
  let((points)
    when(depth>12 || length(cv~>shapes)+length(cv~>instances)+length(cv~>vias)>30000
      error("OA preview hierarchy exceeds budget"))
    foreach(s cv~>shapes
      when(member(s~>objType list("line" "path" "polygon" "rect" "label"))
        points=cond((s~>objType=="label" list(s~>xy)) (s~>objType=="rect" s~>bBox) (t s~>points))
        when(points
          captureBudget=captureBudget-length(points)
          when(captureBudget<0 error("OA preview coordinate budget exceeded"))
          captureRows=cons(list(s~>objType s~>layerName
            mapcar(lambda((p) dbTransformPoint(p xf)) points)
            when(s~>objType=="label" s~>theLabel)) captureRows))))
    foreach(i cv~>instances
      captureBudget=captureBudget-1
      when(captureBudget<0 error("OA preview instance budget exceeded"))
      esCaptureVisit(i~>master dbConcatTransform(i~>transform xf) depth+1)
      when(depth==0 && i~>bBox
        captureRows=cons(list("label" "instance" list(centerBox(i~>bBox)) i~>name) captureRows)))
    foreach(v cv~>vias
      captureBudget=captureBudget-2
      when(captureBudget<0 error("OA preview via budget exceeded"))
      when(v~>bBox captureRows=cons(list("rect" "via" dbTransformBBox(v~>bBox xf) nil) captureRows)))
    when(cv~>mosaics error("Native mosaic requires a streamed GDS geometry preview"))))
procedure(esCaptureShapes(cv)
  let((captureRows captureBudget)
    captureBudget=60000
    esCaptureVisit(cv list(0:0 "R0" 1.0) 0)
    reverse(captureRows)))
"""


def geometry_skill(lib, cell, view):
    from .virtuoso_vxl_pv import q
    return _GEOMETRY + f"""
      let((cv)
        cv=dbOpenCellViewByType({q(lib)} {q(cell)} {q(view)} nil "r")
        unless(cv && cv~>mode=="r" && !cv~>modifiedButNotSaved error("Saved OA view required"))
        unwindProtect(list("geometry" car(errset(esCaptureShapes(cv) nil))) dbClose(cv)))
    """


def capture_skill(request, *, graphical=True):
    from .virtuoso_vxl_pv import q
    views = " ".join(f"list({q(v)} {q(request.get('_oa_views', {}).get(v, v))})" for v in request["views"])
    gui = f"""
      w=deOpenCellView({q(request["lib"])} {q(request["cell"])} actualView
        cond((view=="layout" "maskLayout") (view=="symbol" "schematicSymbol") (t "schematic")) nil "r")
      hiFlush()
      unless(w && geGetWindowCellView(w)==cv error("Cannot realize the saved view"))
      hiResizeWindow(w list(20:20 {request["width"] + 100}:{request["height"] + 100}))
      hiFlush()
      when(view=="layout"
        leSetAllLayerVisible(t)
        envSetVal("graphic" "stopLevel" 'int 20))
      bbox=cv~>bBox
      if(bbox then
        pad=max(0.001 0.05*max(xCoord(cadr(bbox))-xCoord(car(bbox))
                               yCoord(cadr(bbox))-yCoord(car(bbox))))
        hiZoomIn(w list(list(xCoord(car(bbox))-pad yCoord(car(bbox))-pad)
                        list(xCoord(cadr(bbox))+pad yCoord(cadr(bbox))+pad)))
      else hiZoomAbsoluteScale(w 0.95))
      hiRedraw(w) hiFlush()
      when(isCallable('hiExportImage) &&
           car(errset(hiExportImage(?fileName png ?window w ?width {request["width"]} ?height {request["height"]}
                                   ?fileType "png" ?keepAspect nil ?decorations nil) t))
        method="hiExportImage")
      unless(method && isFile(png)
        method=nil
        when(isCallable('hiWindowSaveImage) &&
             car(errset(hiWindowSaveImage(?target w ?path png ?format "png" ?toplevel nil ?centralWidget t) t))
          method="hiWindowSaveImage"))
    """ if graphical else ""
    # Only accept canonical simple native file names in the ipc command.
    start = 'hiRegTimer("esCaptureViews()" 10)' if graphical else "esCaptureViews()"
    return _GEOMETRY + f"""
procedure(esCaptureDigest(file)
  let((child result)
    unless(stringp(file) && pcreMatchp("^/[A-Za-z0-9_./+-]+$" file) error("Invalid saved OA path"))
    child=ipcBeginProcess(strcat("/usr/bin/sha256sum -- " file))
    ipcWait(child) result=ipcReadProcess(child)
    unless(ipcGetExitStatus(child)==0 && strlen(result)>=64 error("Unable to hash OA input"))
    substring(result 1 64)))
procedure(esCaptureOne(view actualView)
  let((file cv w f sha method png pts bbox pad)
    unwindProtect(progn(
      file=ddGetObj({q(request["lib"])} {q(request["cell"])} actualView
        cond((view=="schematic" "sch.oa") (view=="symbol" "symbol.oa") (t "layout.oa")))~>readPath
      sha=esCaptureDigest(file)
      cv=dbOpenCellViewByType({q(request["lib"])} {q(request["cell"])} actualView nil "r")
      unless(cv && cv~>mode=="r" && !cv~>modifiedButNotSaved error("Saved read-only OA required"))
      png=strcat(view ".png")
      pts=car(errset(esCaptureShapes(cv) nil))
      when(pts
        f=outfile(strcat(view ".geometry"))
        foreach(row pts
          fprintf(f "%s\\t%s\\t%L" car(row) cadr(row) or(nth(3 row) ""))
          foreach(point caddr(row) fprintf(f "\\t%g %g" xCoord(point) yCoord(point)))
          fprintf(f "\\n"))
        close(f) f=nil)
      errset(progn({gui or "nil"}) t)
      unless(equal(sha esCaptureDigest(file)) error("Saved OA changed during capture"))
      f=outfile(strcat(view ".receipt"))
      fprintf(f "%s\\n%s\\n" sha or(method "geometry"))
    ) progn(when(f close(f)) when(w hiCloseWindow(w)) when(cv dbClose(cv))))))
procedure(esCaptureViews()
  foreach(pair list({views})
    unless(isFile(strcat(car(pair) ".receipt")) errset(esCaptureOne(car(pair) cadr(pair)) t)))
  exit(0))
{start}
"""


def capture_sources(request, config):
    from .managed_workspace import SITE_VIRTUOSO
    mapping = config["source_cds_lib"]
    launcher = config["launcher"]
    if Path(launcher).name == "private-launch":
        # This bridge launcher always starts its own -nograph X server. Use its site executable.
        launcher = SITE_VIRTUOSO
    if not all(isinstance(p, str) and re.fullmatch(r"/[A-Za-z0-9_.+/-]+", p) and ".." not in Path(p).parts
               for p in (launcher, mapping)):
        raise ValueError("Invalid capture profile paths")
    width, height = request["width"], request["height"]
    inner = r'''set -eu
display=${DISPLAY#:}
[[ $display =~ ^[1-9][0-9]*$ ]]
pid=$(cat "/tmp/.X${display}-lock")
read -r pid <<< "$pid"
[[ $pid =~ ^[1-9][0-9]*$ && $(cat "/proc/$pid/comm") == Xvfb ]]
cmp -s "/proc/$pid/cgroup" /proc/self/cgroup
start=$(awk '{print $22}' "/proc/$pid/stat")
printf '%s %s %s\n' "$display" "$pid" "$start" > display.identity
exec /usr/bin/dbus-run-session -- "$@"
'''
    script = r'''set -eu
umask 077
work=$PWD
scratch=$(mktemp -d "$work/capture.XXXXXXXX")
finish() {
  status=$?
  trap - EXIT
  if [[ -s display.identity ]]; then
    read -r display pid start < display.identity
    # xvfb-run signals its server on exit without waiting for the socket to disappear.
    for ((check=0; check<20; check++)); do
      pid_gone=0 socket_gone=0
      if [[ $(awk '{print $22}' "/proc/$pid/stat" 2>/dev/null) != "$start" ]]; then pid_gone=1; fi
      if [[ ! -e /tmp/.X11-unix/X$display && ! -e /tmp/.X${display}-lock ]]; then socket_gone=1; fi
      if ((pid_gone && socket_gone)); then break; fi
      sleep 0.1
    done
    printf '%s %s %s %s %s\n' "$display" "$pid" "$start" "$pid_gone" "$socket_gone" > display.after
  fi
  rm -rf -- "$scratch"
  exit "$status"
}
trap finish EXIT
trap 'exit 124' HUP INT TERM
unset DISPLAY WAYLAND_DISPLAY XAUTHORITY DBUS_SESSION_BUS_ADDRESS AT_SPI_BUS_ADDRESS SESSION_MANAGER CDS_NOGRAPH_DISPLAY
export TMPDIR="$scratch/tmp" XDG_RUNTIME_DIR="$scratch/xdg" XAUTHORITY="$scratch/xauth"
mkdir -m 700 "$TMPDIR" "$XDG_RUNTIME_DIR"
touch "$XAUTHORITY"
# native_admission.py assigned this job its private HOME and bounded user scope.
[[ "$HOME" == "$(dirname "$work")/home" ]]
export EDA_WORKDIR="$work" CDS_WORKAREA="$work" CDS_PROJECT="$work"
group_alive=0
if command -v xvfb-run >/dev/null && command -v Xvfb >/dev/null && command -v xauth >/dev/null; then
  touch attempted
  # Run the GUI branch in its own process group. A timeout must terminate the
  # whole group before the batch fallback is allowed to start.
  timed_out=0 gui_status=0
  /usr/bin/setsid --wait /usr/bin/xvfb-run -a -f "$XAUTHORITY" -s @SCREEN@ \
    /bin/bash isolated.sh @LAUNCH@ -nocdsinit -cdslib @MAP@ -log "$work/gui.log" -restore "$work/gui.il" &
  gui_pid=$!
  printf '%s\n' "$gui_pid" > gui.pid
  deadline=$((SECONDS + 105))
  while kill -0 "$gui_pid" 2>/dev/null; do
    if (( SECONDS >= deadline )); then
      timed_out=1
      kill -TERM -- "-$gui_pid" 2>/dev/null || true
      sleep 5
      kill -KILL -- "-$gui_pid" 2>/dev/null || true
      break
    fi
    sleep 1
  done
  wait "$gui_pid" || gui_status=$?
  group_alive=0
  pgrep -g "$gui_pid" >/dev/null 2>&1 && group_alive=1
  printf '%s %s %s %s\n' "$gui_pid" "$gui_status" "$timed_out" "$group_alive" > gui.after
else
  touch not-started
fi
@BATCH@
'''
    # For sites with only headless Virtuoso, the same read-only OA geometry reader feeds the local renderer.
    checks = " || ".join(f"[[ ! -s {v}.receipt ]]" for v in request["views"])
    batch = (f'if (( group_alive == 0 )); then if {checks}; then /usr/bin/timeout -k 4 50 /usr/bin/dbus-run-session -- {shlex.quote(launcher)} '
             f'-nographE -nocdsinit -cdslib {shlex.quote(mapping)} -log "$work/batch.log" '
             '-restore "$work/batch.il" || true; fi; fi') if checks else ""
    return {"gui.il": capture_skill(request), "batch.il": capture_skill(request, graphical=False),
            "isolated.sh": inner, "capture.sh": script.replace("@SCREEN@", shlex.quote(
                f"-screen 0 {width+128}x{height+128}x24 -nolisten tcp")).replace(
                    "@LAUNCH@", shlex.quote(launcher)).replace("@MAP@", shlex.quote(mapping)).replace("@BATCH@", batch)}


def _teardown(root, state, cleanup, unit):
    identity, after = root / "display.identity", root / "display.after"
    empty = (state.get("termination_verified") is True and not state.get("collection_error")
             and cleanup.get("released") is True and Path(cleanup.get("group", "")).name == unit + ".scope")
    if not identity.exists() and (root/"not-started").exists() and not (root/"attempted").exists():
        return {"xvfb_started": False, "xvfb_exited": None, "cgroup_empty": empty}
    before = identity.read_text().split() if identity.is_file() else []
    fields = after.read_text().split() if after.is_file() else []
    bound = (len(before) == 3 and all(v.isdigit() and int(v)>0 for v in before)
             and len(fields)==5 and fields[:3]==before)
    pid, socket = bound and fields[3]=="1", bound and fields[4]=="1"
    gui_after = root / "gui.after"
    gui_fields = gui_after.read_text().split() if gui_after.is_file() else []
    # Older capture receipts predate the GUI process-group marker. Preserve
    # their display teardown evidence, while requiring the marker whenever a
    # new GUI launcher produced a gui.pid file.
    gui_group_exited = (not (root / "gui.pid").is_file()
                        or len(gui_fields) == 4 and gui_fields[3] == "0")
    return {"xvfb_started": True, "xvfb_exited": bool(pid and socket and empty and gui_group_exited), "pid_gone": pid,
            "socket_gone": socket, "cgroup_empty": empty, "gui_group_exited": gui_group_exited,
            "identity": before}


def _gds_shapes(data, top):
    """Resolve GDS boundaries, paths, texts and transformed SREF/AREF geometry in database units."""
    stream = io.BytesIO(data)
    cells, cell, item, count = {}, None, None, 0
    ended = False
    while header := stream.read(4):
        if len(header) != 4:
            raise ValueError("Incomplete GDS header")
        size, kind, _ = struct.unpack(">HBB", header)
        if size < 4 or size % 2:
            raise ValueError("Invalid GDS record size")
        raw = stream.read(size-4)
        if len(raw) != size-4:
            raise ValueError("Truncated GDS record")
        if kind == 4:
            ended = True
            break
        if kind == 6:
            cell = raw.rstrip(b"\0").decode("ascii")
            if cell in cells:
                raise ValueError("Duplicate GDS structure")
            cells[cell] = []
        elif kind in (8, 9, 10, 11, 12, 45):
            item = {"type": kind, "layer": 0}
        elif item is not None:
            if kind == 16:
                coords = struct.unpack(f">{len(raw)//4}i", raw)
                item["xy"] = list(zip(coords[::2], coords[1::2], strict=True))
                count += len(coords)//2
                if count > 500_000:
                    raise ValueError("GDS coordinate budget exceeded")
            elif kind in (13, 26, 33):
                item[kind] = int.from_bytes(raw, "big")
            elif kind in (18, 25):
                item["name"] = raw.rstrip(b"\0").decode("ascii")
            elif kind == 19:
                item["array"] = struct.unpack(">hh", raw)
            elif kind in (27, 28):
                if len(raw) != 8:
                    raise ValueError("Invalid GDS transform")
                item[kind] = (-1 if raw[0]&128 else 1)*16**((raw[0]&127)-64)*int.from_bytes(raw[1:], "big")/2**56
            elif kind == 15:
                item["width"] = int.from_bytes(raw, "big", signed=True)
            elif kind == 17:
                if cell is None or not item.get("xy"):
                    raise ValueError("Incomplete GDS element")
                cells[cell].append(item)
                item = None
    if not ended or top not in cells or item is not None:
        raise ValueError("Missing completed GDS top")
    budget = 500_000
    def expand(name, transform, ancestors):
        nonlocal budget
        if name in ancestors or len(ancestors)>40 or name not in cells:
            raise ValueError("Invalid GDS hierarchy")
        a,b,c,d,x,y = transform
        for row in cells[name]:
            xy = [(a*u+b*v+x, c*u+d*v+y) for u,v in row["xy"]]
            budget -= len(xy)
            if budget < 0:
                raise ValueError("Expanded GDS geometry exceeds budget")
            kind = row["type"]
            if kind in (10, 11):
                cols, rows = row.get("array", (1,1))
                if min(cols, rows)<=0 or cols*rows>budget or len(xy) != (3 if kind==11 else 1):
                    raise ValueError("Invalid GDS reference array")
                if row.get(26, 0) & 6:
                    raise ValueError("Absolute GDS hierarchy transform unsupported")
                angle = math.radians(row.get(28, 0))
                z, flip = row.get(27, 1), -1 if row.get(26,0)&32768 else 1
                u, v = z*math.cos(angle), z*math.sin(angle)
                mx = (a*u+b*v, (-a*v+b*u)*flip, c*u+d*v, (-c*v+d*u)*flip)
                for j in range(rows):
                    for i in range(cols):
                        origin = [xy[0][k] + (i*(xy[1][k]-xy[0][k])/cols+j*(xy[2][k]-xy[0][k])/rows
                                              if kind==11 else 0) for k in (0,1)]
                        budget -= 1
                        if budget < 0:
                            raise ValueError("Expanded GDS instance budget exceeded")
                        yield from expand(row["name"], (*mx,*origin), (*ancestors,name))
            else:
                shape = "label" if kind==12 else "path" if kind==9 else "polygon"
                if kind==9 and row.get(33,0)!=0:
                    raise ValueError("Unsupported GDS path caps")
                yield [shape, str(row.get(13,0)), xy, row.get("name"),
                       abs(row.get("width",0))*(1 if row.get("width",0)<0 else math.hypot(a,c))]
    return list(expand(top, (1,0,0,1,0,0), ()))


def render_geometry(rows, path, width, height):
    from PIL import Image, ImageDraw

    if not rows or len(rows)>150000 or not (1600<=width<=4096 and 480<=height<=4096):
        raise ValueError("Missing geometry or oversized preview")
    low, high = [math.inf, math.inf], [-math.inf, -math.inf]
    for kind, _, points, *_ in rows:
        if not points or kind not in {"line", "rect", "path", "polygon", "label"}:
            raise ValueError("Invalid OA geometry record")
        for xy in points:
            if len(xy)!=2 or not all(math.isfinite(float(v)) for v in xy):
                raise ValueError("Non-finite geometry")
            for k in (0,1):
                low[k], high[k] = min(low[k],float(xy[k])), max(high[k],float(xy[k]))
    scale = min((width-80)/max(1e-12,high[0]-low[0]), (height-80)/max(1e-12,high[1]-low[1]))
    canvas = Image.new("RGB", (width,height), (18,24,33))
    draw = ImageDraw.Draw(canvas, "RGBA")
    for kind, layer, points, label, *line_width in sorted(rows, key=lambda r: (r[0]=="label",str(r[1]))):
        xy = [(round(width/2+(float(x)-(low[0]+high[0])/2)*scale),
               round(height/2-(float(y)-(low[1]+high[1])/2)*scale)) for x,y in points]
        rgb = tuple(96+n%154 for n in hashlib.sha256(str(layer).encode()).digest()[:3])
        if kind=="label":
            draw.text(xy[0], str(label), fill=(245,236,197), font_size=16, stroke_width=1, stroke_fill=(18,24,33))
        elif kind=="rect":
            a,b = xy
            draw.rectangle((min(a[0],b[0]), min(a[1],b[1]), max(a[0],b[0]), max(a[1],b[1])),
                           fill=(*rgb,45), outline=(*rgb,180))
        elif kind=="polygon":
            draw.polygon(xy, fill=(*rgb,45), outline=(*rgb,180))
        else:
            draw.line(xy, fill=(*rgb,220), width=min(width,max(2,round((line_width or [0])[0]*scale))))
    canvas.save(path, format="PNG")


def _saved_geometry(path):
    rows = []
    if path.stat().st_size > 12*1024*1024:
        raise ValueError("OA geometry exceeds capture budget")
    for line in path.read_text().splitlines():
        fields = line.split("\t")
        if len(fields) < 4:
            raise ValueError("Malformed OA geometry record")
        kind, layer, label, *points = fields
        try:
            decoded = json.loads(label)
        except json.JSONDecodeError:
            if label.strip().lower() in {"", "nil", "none"}:
                decoded = None
            else:
                decoded = label.strip().strip('"')
        rows.append([kind, layer, [list(map(float, xy.split())) for xy in points], decoded])
    return rows


def _frozen_inputs(ctx, request):
    refs = ctx.stage_inputs or {}
    expected, fallbacks, views = {}, {}, {}
    for view, role in (("schematic", "schematic_rev"), ("layout", "layout_rev")):
        if view not in request["views"] or not refs.get(role):
            continue
        doc = read_json_artifact(ctx, refs[role])
        design = doc.get("layout" if view == "layout" else "schematic", doc.get("design", doc))
        physical = design.get("view", "")
        digest = design.get("revision_sha256", "")
        if ((design.get("lib"), design.get("cell")) != (request["lib"], request["cell"])
                or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}", physical)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or (view == "layout" and physical in {"schematic", "symbol"})
                or (view == "schematic" and physical != view)):
            raise ValueError("Frozen capture source identifies another cellview")
        expected[view], views[view] = digest, physical
        gds = doc.get("gds") or design.get("gds")
        if view=="layout" and gds and gds == refs.get("gds", gds):
            fallbacks[view] = ("gds_geometry", gds)
        if view=="schematic":
            geometry = doc.get("geometry")
            if geometry is None and ctx.artifact_job:
                producer = ctx.artifact_job(refs[role]["job_id"])
                receipt = (producer.get("observation") or {}).get("data", {}).get("native_receipt", {})
                if receipt.get("outputs", {}).get(role) == refs[role]:
                    geometry = next((r for r in receipt["evidence"] if r["kind"] == "saved_schematic_geometry"
                                     and r["job_id"] == refs[role]["job_id"]), None)
            if geometry:
                fallbacks[view] = ("oa_geometry", geometry)
    return expected, fallbacks, views


def _native_capture(ctx, request, config):
    from .eda import RemoteJob, run_with_native_limits

    if config["host_alias"] != ctx.settings.ssh_alias:
        raise ValueError("Capture profile belongs to another execution host")
    job = RemoteJob(ctx, "view-capture")
    files = ["display.identity", "display.after", "gui.pid", "gui.after", "attempted", "not-started", "gui.log", "batch.log"]
    files.extend(f"{view}.{ext}" for view in request["views"] for ext in ("receipt", "png", "geometry"))
    state = run_with_native_limits(job, capture_sources(request, config), ["/bin/bash", "capture.sh"],
                                   timeout=180, collect=tuple("run/"+name for name in files), cadence_mps=True)
    root = job.local/"evidence/run"
    if state.get("state") == "not_run" and not (root/"attempted").exists():
        return root, {"xvfb_started": False, "xvfb_exited": None, "reason": state.get("error", "not admitted")}
    cleanup_file = job.local/"native-cleanup.json"
    cleanup = json.loads(cleanup_file.read_bytes()) if cleanup_file.is_file() else {}
    return root, {**_teardown(root, state, cleanup, "edastack-native-"+job.id),
                  "native_state": state.get("state", "unknown")}


def _native_png(path, width, height, *, fitted=None):
    from PIL import Image, ImageChops

    if not path.is_file() or not 0 < path.stat().st_size <= 64*1024*1024:
        return False
    try:
        with Image.open(path) as im:
            if im.format != "PNG" or not (1600 <= im.width <= 4224 and 480 <= im.height <= 4224):
                return False
            if im.size != (width, height) and fitted is None:
                return False
            im.verify()
        with Image.open(path) as im:
            rgb = im.convert("RGB")
            background = rgb.getpixel((0, 0))
            if not ImageChops.difference(rgb, Image.new("RGB", rgb.size, background)).getbbox():
                return False
            if im.size != (width, height):
                rgb.thumbnail((width, height), Image.Resampling.LANCZOS)
                canvas = Image.new("RGB", (width, height), background)
                canvas.paste(rgb, ((width - rgb.width)//2, (height - rgb.height)//2))
                canvas.save(fitted, format="PNG")
            return True
    except (OSError, ValueError):
        return False


def perform_capture(args, ctx):
    from .virtuoso_adapter import NotConfigured, _managed_profile

    try:
        req = validate_capture(args)
        _, config = _managed_profile(ctx, req.get("profile"))
        expected, fallback, req["_oa_views"] = _frozen_inputs(ctx, req)
        root, cleanup = (None, {"xvfb_started": False, "xvfb_exited": None})
        if config and getattr(ctx.settings, "execution_backend", "local_ssh") == "local_ssh":
            root, cleanup = _native_capture(ctx, req, config)
        if (cleanup["xvfb_started"] and cleanup.get("xvfb_exited") is not True
                or cleanup.get("cgroup_empty") is False):
            return Observation(execution_status="unknown", summary="Isolated display teardown could not be verified",
                               data=cleanup)
        if cleanup.get("native_state") in {"unknown", "cancelled"}:
            return Observation(execution_status=cleanup["native_state"], summary="Private capture did not complete",
                               data=cleanup)
        out = ctx.work_dir/("view-capture-"+uuid.uuid4().hex[:12])
        out.mkdir(mode=0o700)
        images, artifacts, errors = {}, [], []
        for view in req["views"]:
            png = out/(view+".png")
            digest, method, source, revision_error = None, None, None, None
            receipt = root/(view+".receipt") if root else None
            if receipt and receipt.is_file():
                lines = receipt.read_text().splitlines()
                if (len(lines) != 2 or not re.fullmatch(r"[0-9a-f]{64}", lines[0])
                        or lines[0] != expected.get(view, lines[0])):
                    revision_error = f"Capture revision differs from the saved {view} input"
                else:
                    digest, method = lines
            if method:
                native = root/(view+".png")
                if (method in {"hiExportImage", "hiWindowSaveImage"} and cleanup["xvfb_exited"] is True
                        and _native_png(native, req["width"], req["height"],
                                        fitted=png if method == "hiWindowSaveImage" else None)):
                    if not png.is_file():
                        png = native
                elif (view not in fallback or view != "layout") and (root/(view+".geometry")).is_file():
                    method = "oa_geometry"
                    render_geometry(_saved_geometry(root/(view+".geometry")), png, req["width"], req["height"])
                else:
                    method = None
            if not method and view in fallback:
                method, source = fallback[view]
                digest = expected[view]
                if method=="gds_geometry":
                    rows = _gds_shapes(read_artifact(ctx, source, limit=32*1024*1024), req["cell"])
                else:
                    geometry = read_json_artifact(ctx, source)
                    if (geometry.get("lib"), geometry.get("cell"), geometry.get("view"), geometry.get("oa_sha256")) != (
                            req["lib"], req["cell"], view, digest):
                        raise ValueError("Frozen OA drawing geometry differs from its revision")
                    rows = geometry["shapes"]
                render_geometry(rows, png, req["width"], req["height"])
            if not method or not _native_png(png, req["width"], req["height"]):
                errors.append(revision_error or f"No verified {view} PNG or saved geometry for this cell")
                continue
            ref = artifact_ref(ctx, png, "view_png")
            images[view] = {"lib": req["lib"], "cell": req["cell"], "view": req["_oa_views"].get(view, view),
                            "render_method": method, "oa_sha256": digest, "artifact": ref,
                            **({"source_artifact": source} if source else {})}
            artifacts.append({"path": str(png), "kind": ref["kind"], "sha256": ref["sha256"], "bytes": ref["bytes"]})
        return Observation(execution_status="succeeded" if not errors else "failed" if images or config else "not_run",
                           verification_status="passed" if not errors else "partial" if images else "not_evaluated",
                           summary=f"Captured {len(images)} of {len(req['views'])} saved views.",
                           errors=errors, artifacts=artifacts, data={**cleanup, "images": images},
                           evidence_level="structural")
    except (ValueError, OSError, KeyError, TypeError, struct.error, NotConfigured) as exc:
        return Observation(execution_status="failed", summary=str(exc), verification_status="not_evaluated")
