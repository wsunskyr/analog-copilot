"""Read and answer a modal Virtuoso dialog that holds the CIW.

The bridge finds the dialogs of the connected Virtuoso process out of band
(dialogs.inspect: X11 metadata, no SKILL), so this works while the CIW is
blocked. The model cannot see images, so each dialog is captured and its text
and buttons are read by OCR on this host. press clicks one button by its label
inside that exact window, after checking that the window still shows it.
"""
from __future__ import annotations

import re
import shlex
import time
from pathlib import Path

_OCR = None


def normalize(label: str) -> str:
    """OCR drops spaces ("UpdateandRun"); compare labels without them."""
    return re.sub(r"[^a-z0-9]", "", label.lower())


def read_lines(image: Path) -> tuple[list[dict], int, int]:
    """OCR text lines of a dialog image: [{text, x, y, w, h}] in image pixels, top to bottom."""
    global _OCR
    from PIL import Image
    from rapidocr_onnxruntime import RapidOCR
    if _OCR is None:
        _OCR = RapidOCR()
    width, height = Image.open(image).size
    found, _ = _OCR(str(image))
    lines = []
    for box, text, _score in found or []:
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        lines.append({"text": text, "x": int(min(xs)), "y": int(min(ys)),
                      "w": int(max(xs) - min(xs)), "h": int(max(ys) - min(ys))})
    return sorted(lines, key=lambda line: (line["y"], line["x"])), width, height


def buttons(lines: list[dict], width: int, height: int) -> list[dict]:
    """Short lines in the bottom part of the dialog, left to right: its push buttons."""
    rows = [line for line in lines if line["y"] >= height * 0.55 and len(line["text"]) <= 24
            and line["w"] <= width * 0.4 and not line["text"].rstrip().endswith((".", ":"))]
    if not rows:
        return []
    bottom = max(line["y"] for line in rows)
    # Buttons sit on one row; text lines above that row are part of the message.
    row = [line for line in rows if abs(line["y"] - bottom) <= 12]
    return [{"label": line["text"], "x": line["x"] + line["w"] // 2, "y": line["y"] + line["h"] // 2}
            for line in sorted(row, key=lambda line: line["x"])]


def _env(display: str, pid: int) -> str:
    return (f"export DISPLAY={shlex.quote(display)}; "
            f"export XAUTHORITY=$(tr '\\0' '\\n' </proc/{pid}/environ | sed -n 's/^XAUTHORITY=//p'); ")


def _origin(window: str) -> str:
    return (f"read X Y < <(xwininfo -id {shlex.quote(window)} | awk '/Absolute upper-left X/{{x=$4}}"
            f"/Absolute upper-left Y/{{y=$4}} END{{print x, y}}'); ")


def _read_dialog(client, report, dialog: dict, directory: Path, remaining) -> dict:
    window = dialog["window_id"]
    remote = f"/tmp/edastack-dialog-{normalize(window)}.png"
    shot = client.ssh_runner.run_command(_env(report.target.display, report.target.pid)
                                         + f"import -window {shlex.quote(window)} {remote}", timeout=min(30, remaining()))
    image = directory / f"dialog_{normalize(window)}.png"
    client.download_file(remote, image, timeout=max(5, int(min(30, remaining()))))
    entry = {"window": window, "title": dialog.get("title", ""), "geometry": dialog.get("geometry", {})}
    if shot.returncode or not image.is_file():
        return entry | {"error": "could not capture the dialog: " + (shot.stderr or "")[-300:]}
    lines, width, height = read_lines(image)
    found = buttons(lines, width, height)
    labels = {normalize(b["label"]) for b in found}
    return entry | {"image_path": str(image), "buttons": found,
                    "text": " / ".join(line["text"] for line in lines if normalize(line["text"]) not in labels)}


def inspect(client, directory: Path, remaining, *, expected_pid=None) -> dict:
    """Every dialog of the connected Virtuoso with its text and buttons; sends no SKILL."""
    pid = client.dialogs.connected_pid(timeout=min(15, remaining()))
    if expected_pid is not None and pid != expected_pid:
        raise ValueError("Connected Virtuoso PID does not match the original stage dialog")
    report = client.dialogs.inspect(pid=pid, timeout=min(15, remaining()))
    dialogs = [_read_dialog(client, report, d, directory, remaining) for d in report.dialogs]
    return {"status": report.status, "pid": pid, "display": report.target.display,
            "diagnostics": report.diagnostics, "dialogs": dialogs}


def press(client, window: str, label: str, directory: Path, remaining, *,
          expected=None, before_click=None, expected_title=None) -> dict:
    """Click the button labelled label in dialog window, then report whether the dialog closed."""
    kwargs = {"expected_pid": expected["pid"]} if expected else {}
    before = inspect(client, directory, remaining, **kwargs)
    dialog = next((d for d in before["dialogs"] if d["window"] == window), None)
    if dialog is None:
        return {"pressed": False, "reason": f"no open dialog {window}", "inspection": before}
    if expected_title is not None and dialog["title"] != expected_title:
        return {"pressed": False, "reason": "dialog title no longer matches the approved recovery", "inspection": before}
    if expected is not None and expected != {"pid": before["pid"], "display": before["display"],
                                             "window": window, "title": dialog["title"]}:
        return {"pressed": False, "reason": "dialog no longer belongs to the original stage request",
                "inspection": before}
    target = next((b for b in dialog.get("buttons", []) if normalize(b["label"]) == normalize(label)), None)
    if target is None:
        return {"pressed": False, "reason": f"{label!r} is not a button of {dialog['title']!r}; buttons: "
                + ", ".join(b["label"] for b in dialog.get("buttons", [])), "inspection": before}
    if before_click is not None and not before_click():
        return {"pressed": False, "reason": "original Virtuoso request is no longer confirmed pending"}
    click = (_env(before["display"], before["pid"]) + _origin(window)
             + f"xdotool windowactivate --sync {shlex.quote(window)} >/dev/null 2>&1; "
             + f"xdotool mousemove $((X+{target['x']})) $((Y+{target['y']})) click 1")
    shell = client.ssh_runner.run_command("bash -c " + shlex.quote(click), timeout=min(30, remaining()))
    closed = False
    for _ in range(5):
        time.sleep(1)
        after = client.dialogs.inspect(pid=before["pid"], timeout=min(15, remaining()))
        if all(d.get("window_id") != window for d in after.dialogs):
            closed = True
            break
    return {"pressed": True, "closed": closed, "dialog": dialog["title"], "button": target["label"],
            "click_returncode": shell.returncode, "after_status": after.status,
            "remaining_dialogs": [d.get("title", "") for d in after.dialogs]}
