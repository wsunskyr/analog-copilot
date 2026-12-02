"""Layout Explorer constraint variants, run on the Virtuoso host with its system python3.

Changes constraints only through Layout Explorer's own Constraints context menu and
the Lock/Use cells of Layout Results, as a user does, so each change adds prototypes
to the wall. Rows and cells come from the AT-SPI accessibility tree (Animate must be
started with QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1); Qt does not expose its popup menus
there, so menu items are found as text lines in an image of the popup window. No
licensed Layout Explorer API is called. Needs PyGObject (Atspi), xdotool and ImageMagick.

Usage: python3 layout_explorer_driver.py '{"cell": ..., "variants": [{"match", "constraint", "value"}]}'
Without variants it only reads the results table. Prints one JSON object.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

# Labels of a Match node's context menu as (text width px, ink) of their text line with
# the Fusion style and font of this Virtuoso host. Items come and go with the constraints
# (Number of Columns disappears once Number of Rows is set), so labels are matched by
# these signatures rather than by position.
MENU = {"Expand Constraint Hierarchy": (170, 878), "Remove from Constraint": (144, 722),
        "Delete Constraint Sub-Tree": (157, 815), "Rename": (46, 264), "Allow Split": (61, 355),
        "Circuit Type": (67, 352), "End of Row Dummy Columns": (171, 844), "End of Row Dummy Gate Length": (193, 980),
        "Full Finger Count Row End Dummies": (214, 1070), "Maintain Guard Ring": (120, 643),
        "Minimum Routing Over Active Layer": (214, 1064), "Number of Columns": (117, 588), "Number of Rows": (96, 509),
        "Orientation": (65, 361), "Show Schematic Marker": (142, 733), "Style": (27, 175),
        "Top and Bottom Dummy Rows": (179, 920), "Top and Bottom Dummy Rows Gate Width": (250, 1294),
        "Use Source Net For Dummy SDG Nets": (224, 1113)}
STYLES = ("Maximum Contact Sharing", "Common Centroid - Simple Routing - Consistent Orientation",
          "Common Centroid - Maximum Dispersion", "Common Centroid - Cross-Quad",
          "Diff Pair Routing - Cross-Quad - Consistent Orientation", "Diff Pair Routing - Cross-Quad - Maximum Contact Sharing",
          "Common Centroid - Simple Routing - Maximum Contact Sharing", "Maximum Contact Sharing - Common Centroid - Simple Routing",
          "No Interdigitation - Cluster", "Interdigitate - Columns", "Interdigitate - Alternating Rows")
ORIENTATIONS = ("R0", "R90", "R180", "R270", "MX", "MXR90", "MY", "MYR90")
NAMED = {"Style": STYLES, "Orientation": ORIENTATIONS}
# Counted submenus: the first entry, then 1, 2, ... up to what the match allows.
COUNTED = {"Number of Rows": "Any", "Number of Columns": "Any", "Top and Bottom Dummy Rows": "None"}
CONSTRAINTS = tuple(NAMED) + tuple(COUNTED)


def value_index(constraint: str, value) -> int:
    """Row of value in the constraint's submenu; ValueError when it is not one of its values."""
    if constraint in NAMED:
        if value not in NAMED[constraint]:
            raise ValueError(f"{constraint} must be one of: " + ", ".join(NAMED[constraint]))
        return NAMED[constraint].index(value)
    if constraint not in COUNTED:
        raise ValueError("constraint must be one of: " + ", ".join(CONSTRAINTS))
    if str(value) == COUNTED[constraint]:
        return 0
    if not str(value).isdigit() or int(value) < 1:
        raise ValueError(f"{constraint} must be {COUNTED[constraint]} or a positive integer")
    return int(value)


def label_row(rows: list[tuple[int, int, int]], label: str) -> int:
    """Centre y of the menu line whose signature is closest to label's and to no other label's."""
    def cost(row, name):
        width, ink = MENU[name]
        return abs(row[1] - width) + abs(row[2] - ink) / 20
    hits = [row[0] for row in rows if cost(row, label) <= 3 and min(MENU, key=lambda n: cost(row, n)) == label]
    if len(hits) != 1:
        raise RuntimeError(f"the constraint menu offers no single {label!r} item here")
    return hits[0]


def parse_pgm(raw: bytes) -> tuple[int, int, bytes]:
    """8-bit binary PGM (ImageMagick writes no comments)."""
    magic, size, _maxval, data = raw.split(b"\n", 3)
    if magic != b"P5":
        raise ValueError("not a binary PGM")
    width, height = map(int, size.split())
    return width, height, data[:width * height]


def text_rows(width: int, height: int, gray: bytes) -> list[tuple[int, int, int]]:
    """(centre y, text width, ink) of each text line of a menu image; the check-mark and arrow
    columns are ignored. Width and ink identify a label without OCR."""
    bands: list[list[int]] = []
    for y in range(height):
        if any(gray[y * width + x] < 140 for x in range(16, width - 30)):
            if bands and y - bands[-1][1] <= 2:
                bands[-1][1] = y
            else:
                bands.append([y, y])
    rows = []
    for top, bottom in bands:
        if bottom - top < 4:
            continue
        xs = [x for x in range(16, width - 30) for y in range(top, bottom + 1) if gray[y * width + x] < 140]
        ink = sum(255 - gray[y * width + x] for y in range(top, bottom + 1) for x in range(16, width - 30)
                  if gray[y * width + x] < 200) // 100
        rows.append(((top + bottom) // 2, max(xs) - min(xs), ink))
    return rows


def green(width: int, height: int, rgb: bytes, box: tuple[int, int, int, int]) -> bool:
    """Whether the cell box (x, y, w, h in image pixels) shows the green Use tick or closed Lock."""
    x0, y0, w, h = box
    count = 0
    for y in range(max(0, y0), min(height, y0 + h)):
        for x in range(max(0, x0), min(width, x0 + w)):
            r, g, b = rgb[3 * (y * width + x):3 * (y * width + x) + 3]
            count += g > 150 and g - b > 60 and g - r > 15
    return count >= 12


def _near(size: tuple, sizes: list) -> bool:
    # The results table rounds sizes to three significant digits.
    return any(abs(float(size[0]) - w) <= 0.06 and abs(float(size[1]) - h) <= 0.06 for w, h in sizes)


def duplicates(rows: list[dict], same: list) -> list[int]:
    """Results to take off the wall: every used result after the first of a size whose
    prototypes all share one placement (same, from the Animate cache). Results of one size
    with different placements, such as mirrored floorplans, all stay."""
    seen, repeated = [], []
    for i, r in enumerate(rows):
        size = (r["width"], r["height"])
        if r["used"] and _near(size, same):
            if _near(size, seen):
                repeated.append(i)
            seen.append((float(size[0]), float(size[1])))
    return repeated


def _run(*args: str, data: bool = False):
    done = subprocess.run(args, capture_output=True, check=False)
    return done.stdout if data else done.stdout.decode(errors="replace")


class AssistantUnavailable(RuntimeError):
    """The accessibility bus or X11 window has no matching Layout Explorer assistant."""


class Explorer:
    def __init__(self, cell: str):
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
        self.Atspi = Atspi
        self.private = os.getenv("EDASTACK_PRIVATE_ANIMATE") == "1"
        if self.private and (os.getenv("DISPLAY") != ":95" or not os.getenv("XAUTHORITY")
                             or not os.getenv("DBUS_SESSION_BUS_ADDRESS")
                             or "unix:path=/run/user/" in os.environ["DBUS_SESSION_BUS_ADDRESS"]):
            raise RuntimeError("A managed driver requires its private X11 display and D-Bus")
        desktop = Atspi.get_desktop(0)
        self.app = None
        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            if app and app.get_name() == "Animate" and self._cells(app, lambda n: n == cell):
                if self.private:
                    pid = app.get_process_id()
                    try:
                        if Path(f"/proc/{pid}/cgroup").read_text() != Path("/proc/self/cgroup").read_text():
                            continue
                    except OSError:
                        continue
                    if self.app is not None:
                        raise RuntimeError("Multiple Animate applications match the private schematic")
                self.app = app
        if self.app is None:
            raise AssistantUnavailable("Layout Explorer for this schematic is not on the accessibility bus.")
        self.pid = str(self.app.get_process_id())
        for name in ("Constraints", "Results"):
            # Qt learns where its window really is only from a ConfigureNotify of that window; after
            # Virtuoso floats or moves the panel it still maps the pointer with the old position, and
            # clicks on the Lock/Use icons miss. A 1 px resize and back makes it query the position.
            wid, _x, _y = self._x_window(name)
            _wx, _wy, width, height = self._geometry(wid)
            _run("xdotool", "windowsize", wid, str(width - 1), str(height))
            time.sleep(0.3)
            _run("xdotool", "windowsize", wid, str(width), str(height))
        time.sleep(0.5)

    def _walk(self, node, out, keep):
        try:
            if keep(node):
                out.append(node)
            for i in range(node.get_child_count()):
                child = node.get_child_at_index(i)
                if child:
                    self._walk(child, out, keep)
        except Exception:  # widgets can disappear while the tree is read
            pass
        return out

    def _cells(self, root, name_ok):
        return self._walk(root, [], lambda a: a.get_role_name() == "table cell" and name_ok(a.get_name() or ""))

    def _x_window(self, name: str) -> tuple[str, int, int]:
        for wid in _run("xdotool", "search", "--onlyvisible", "--pid", self.pid).split():
            if _run("xdotool", "getwindowname", wid).strip() == name:
                if self.private and _run("xdotool", "getwindowpid", wid).strip() != self.pid:
                    continue
                return (wid, *self._geometry(wid)[:2])
        raise AssistantUnavailable(f"The Layout Explorer {name} panel is not visible.")

    def extents(self, node) -> tuple[int, int, int, int]:
        """Screen box of node. Qt keeps stale screen positions once Virtuoso moves the panel
        (floating, docking), so offsets inside the panel are anchored to its real X window."""
        frame = node
        while frame.get_parent() is not None and frame.get_parent().get_role_name() != "application":
            frame = frame.get_parent()
        e = node.get_extents(self.Atspi.CoordType.SCREEN)
        anchor = frame.get_child_at_index(0).get_extents(self.Atspi.CoordType.SCREEN)
        _wid, wx, wy = self._x_window(frame.get_name())
        # The panel's central widget sits 1 px inside its X window.
        return e.x - anchor.x + wx + 1, e.y - anchor.y + wy, e.width, e.height

    def matches(self) -> list[str]:
        return [c.get_name() for c in self._cells(self.app, lambda n: n.startswith("Match :"))]

    def _table(self):
        for table in self._walk(self.app, [], lambda a: a.get_role_name() == "table"):
            heads = [table.get_child_at_index(i) for i in range(table.get_child_count())]
            names = [h.get_name() for h in heads if h.get_role_name() == "table column header"]
            if "Lock" in names and "Ratio" in names:
                cells = [h for h in heads if h.get_role_name() == "table cell"]
                return [dict(zip(names, cells[k:k + len(names)])) for k in range(0, len(cells) - len(names) + 1, len(names))]
        raise RuntimeError("Layout Results table not found")

    def _geometry(self, wid: str) -> tuple[int, int, int, int]:
        g = dict(line.split("=") for line in _run("xdotool", "getwindowgeometry", "--shell", wid).split())
        return int(g["X"]), int(g["Y"]), int(g["WIDTH"]), int(g["HEIGHT"])

    def rows(self) -> list[dict]:
        """Results rows; retried because Layout Explorer rebuilds the table while it generates."""
        for attempt in range(6):
            try:
                return self._rows()
            except Exception:
                if attempt == 5:
                    raise
                time.sleep(2)

    def _rows(self) -> list[dict]:
        cells = self._table()
        wid, wx, wy = self._x_window("Results")
        raw = _run("import", "-window", wid, "-depth", "8", "ppm:-", data=True)
        _magic, size, _maxval, rgb = raw.split(b"\n", 3)
        width, height = map(int, size.split())
        out = []
        for row in cells:
            def state(column):
                x, y, w, h = self.extents(row[column])
                return green(width, height, rgb, (x - wx + 6, y - wy + 4, w - 12, h - 8))
            out.append({"ratio": row["Ratio"].get_name(), "area": row["Area"].get_name(), "width": row["Width"].get_name(),
                        "height": row["Height"].get_name(), "used": state("Use"), "locked": state("Lock"), "_cells": row})
        return out

    def click(self, node, button: str = "1"):
        x, y, w, h = self.extents(node)
        _run("xdotool", "mousemove", str(x + w // 2), str(y + h // 2), "click", button)

    def _popups(self) -> dict[str, tuple[int, int]]:
        found = {}
        for wid in _run("xdotool", "search", "--onlyvisible", "--pid", self.pid, "--name", "^Animate$").split():
            found[wid] = self._geometry(wid)[:2]
        return found

    def _new_popup(self, before: dict, action, unhover: bool = False) -> tuple[str, int, int, list[int]]:
        action()
        for _ in range(15):
            time.sleep(0.3)
            new = {k: v for k, v in self._popups().items() if k not in before}
            if new:
                wid, (x, y) = next(iter(new.items()))
                if unhover:  # a hovered item is drawn highlighted, which hides its text line
                    _run("xdotool", "mousemove", str(max(0, x - 40)), str(max(0, y - 40)))
                time.sleep(0.5)
                return wid, x, y, text_rows(*parse_pgm(_run("import", "-window", wid, "-colorspace", "gray", "-depth", "8",
                                                            "pgm:-", data=True)))
        raise RuntimeError("the menu did not open")

    def set_constraint(self, match: str, constraint: str, value) -> None:
        index = value_index(constraint, value)
        squeeze = lambda text: "".join(text.split())
        cells = self._cells(self.app, lambda n: n.startswith("Match :") and squeeze(match) in squeeze(n))
        if len(cells) != 1:
            raise ValueError(f"match {match!r} names {len(cells)} constraints; use one of {self.matches()}")
        try:
            menu = self._new_popup(self._popups(), lambda: self.click(cells[0], "3"), unhover=True)
            y = label_row(menu[3], constraint)
            sub = self._new_popup(self._popups(), lambda: _run("xdotool", "mousemove", str(menu[1] + 60),
                                                               str(menu[2] + y), "click", "1"))
            if (constraint in NAMED and len(sub[3]) != len(NAMED[constraint])) or index >= len(sub[3]):
                raise ValueError(f"{constraint} offers {len(sub[3])} values here; {value!r} is not one of them")
            _run("xdotool", "mousemove", str(sub[1] + 60), str(sub[2] + sub[3][index][0]), "click", "1")
        except Exception:
            # Close the menus, including one that opens late while Layout Explorer is busy.
            _run("xdotool", "key", "Escape", "key", "Escape")
            time.sleep(3)
            if self._popups():
                _run("xdotool", "key", "Escape", "key", "Escape")
            raise

    def settle(self, before: list, timeout: float = 150) -> bool:
        """Wait until the results differ from before and then stay unchanged for four reads."""
        def snap():
            try:
                return [(r["Ratio"].get_name(), r["Area"].get_name(), r["Width"].get_name()) for r in self._table()]
            except Exception:  # the table is being rebuilt
                return None
        start, last, same = time.monotonic(), None, 0
        while time.monotonic() - start < timeout:
            time.sleep(3)
            now = snap()
            if now == before:
                if time.monotonic() - start > 60:
                    return False
                continue
            same = same + 1 if now is not None and now == last else 0
            last = now
            if same >= 3:
                return True
        return True


def keep_new(explorer: "Explorer", same: list) -> None:
    """Show every new result, take repeats of one placement off the wall, lock the rest.

    A regenerated result inherits its row's Use cell, so new results in hidden rows are
    shown first. Also run before each change: a result can land after its change was
    judged unchanged.
    """
    rows = explorer.rows()
    for row in rows:
        if not row["locked"] and not row["used"]:
            explorer.click(row["_cells"]["Use"])
            time.sleep(0.5)
    rows = explorer.rows()
    for i in duplicates(rows, same):
        explorer.click(rows[i]["_cells"]["Use"])
        time.sleep(0.5)
    for row in explorer.rows():
        if row["used"] and not row["locked"]:
            explorer.click(row["_cells"]["Lock"])
            time.sleep(0.5)


def public(rows: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if k != "_cells"} for r in rows]


def auto_variants(matches: list[str]) -> list[dict]:
    """Rows 2 on every match, then rows 1: the changes that most often give a new floorplan."""
    names = [m.replace("Match :", "").strip() for m in matches]
    return [{"match": name, "constraint": "Number of Rows", "value": value} for value in ("2", "1") for name in names]


def loaded(explorer, seconds: float = 6) -> tuple[list[str], list[dict]]:
    """Allow a short interval for Qt to build its accessibility tree."""
    end = time.monotonic() + max(0, seconds)
    while True:
        matches = explorer.matches()
        try:
            rows = explorer._rows()
        except AssistantUnavailable:
            raise
        except Exception:  # the table is not built yet
            rows = []
        remaining = end - time.monotonic()
        if (matches and rows) or remaining <= 0:
            return matches, rows
        time.sleep(min(2, remaining))


def vary(cell: str, variants: list[dict], same: list, seconds: float = 280) -> dict:
    explorer = Explorer(cell)
    matches, rows = loaded(explorer, min(6, seconds))
    if not rows:
        return {"reason": "no_prototypes", "error": "Layout Results has no prototype rows."}
    if not matches:
        return {"reason": "assistant_unavailable", "error": "Layout Explorer Constraints has no matches."}
    variants = variants or auto_variants(matches)
    report = []
    end = time.monotonic() + seconds
    for variant in variants:
        entry = dict(variant)
        if end - time.monotonic() < 75:  # one change usually settles within a minute
            report.append(entry | {"status": "skipped", "error": "out of time; call vary again"})
            continue
        matches = explorer.matches()
        try:
            keep_new(explorer, same)
            before = [(r["ratio"], r["area"], r["width"]) for r in explorer.rows()]
            explorer.set_constraint(variant["match"], variant["constraint"], variant["value"])
            if explorer.settle(before):
                entry.update(status="generated", new=[public([r])[0] for r in explorer.rows() if not r["locked"]])
                keep_new(explorer, same)
            else:
                entry["status"] = "no_change"
        except Exception as exc:
            entry.update(status="failed", error=str(exc))
        lost = [m for m in matches if m not in explorer.matches()]
        if lost:
            entry["matches_removed"] = lost  # the Undo button of the Constraints panel restores them
        report.append(entry)
    keep_new(explorer, same)
    return {"variants": report, "results": public(explorer.rows()), "matches": explorer.matches()}


def hide(cell: str, same: list) -> dict:
    explorer = Explorer(cell)
    keep_new(explorer, same)
    return {"results": public(explorer.rows()), "matches": explorer.matches()}


def read(cell: str) -> dict:
    explorer = Explorer(cell)
    return {"results": public(explorer.rows()), "matches": explorer.matches()}


if __name__ == "__main__":
    request = json.loads(sys.argv[1])
    try:
        same = request.get("same", [])
        print(json.dumps(vary(request["cell"], request["variants"], same, request.get("seconds", 280))
                         if "variants" in request else hide(request["cell"], same) if "hide" in request
                         else read(request["cell"])))
    except Exception as exc:
        error = {"error": str(exc)}
        if isinstance(exc, AssistantUnavailable):
            error["reason"] = "assistant_unavailable"
        print(json.dumps(error))
