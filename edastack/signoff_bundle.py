"""Archive checked stage evidence under a run's signoff_bundle path."""
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .native_contracts import collected_artifact_root, relative_parts, verified_artifact
from .state import identifier


ARTIFACT_NAMES = {
    "gds": "DUT.gds",
    "cdl": "DUT.cdl",
    "layout_rev": "layout_rev.json",
    "schematic_rev": "schematic_rev.json",
    "pin_contract": "pin_contract.json",
    "drc_receipt": "drc_receipt.json",
    "lvs_receipt": "lvs_receipt.json",
    "pex_manifest": "pex_manifest.json",
    "pre_baseline": "pre_baseline.json",
    "post_report": "post_report.json",
}
_GENERATED = {"manifest.json", "summary.json", "pre_vs_post_summary.json", "pre_vs_post_summary.md",
              "stage_decisions.json", ".publish"}
_SCOPE_FIELDS = ("scope", "requested_stages", "completed_stages", "missing_stages")


def comparison_rows(report):
    return report.get("pre_vs_post", report.get("deltas", []))


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def _file_entry(directory, path):
    with path.open("rb") as stream:
        return {"path": path.relative_to(directory).as_posix(), "bytes": os.fstat(stream.fileno()).st_size,
                "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def _markdown(summary):
    def cell(value):
        return str(value if value is not None else "—").replace("|", "\\|").replace("\n", " ")

    lines = ["# Analog stage evidence", "",
             f"**Verification scope** {summary['scope'].replace('_', ' ')}",
             f"**Scope verification status** {summary['verification_status']}",
             f"**Requested stages** {', '.join(summary['requested_stages']) or 'None'}",
             f"**Completed stages** {', '.join(summary['completed_stages']) or 'None'}",
             f"**Missing stages** {', '.join(summary['missing_stages']) or 'None'}", ""]
    if best := summary.get("best_so_far"):
        lines.extend([f"**Selected Post-Sim iteration** {best['iteration']}",
                      f"**Worst normalized margin** {best['worst_margin']:.6g}", ""])
        if waiver := best.get("waiver"):
            lines.extend([f"Gate 2 margin waiver authorized by card {waiver['card_id']}.", "",
                          *(f"- {cell(name)} has a normalized margin of {value:.6g}."
                            for name, value in waiver["waived_margins"].items()), ""])
    rows = summary["pre_vs_post"]
    if rows:
        lines.extend(["| Metric | Test | Corner | Unit | Pre | Post | Delta | Limits | Status |",
                      "|---|---|---|---|---:|---:|---:|---|---|"])
        for row in rows:
            metric, point = row["metric"], row["point"]
            limit = metric.get("limit", {})
            limits = ", ".join(f"{symbol + '=' if limit.get(f'{side}_closed') else symbol} {limit[side]}"
                               for side, symbol in (("lower", ">"), ("upper", "<"))
                               if limit.get(side) is not None)
            status = row.get("transition") or row["comparison_status"]
            values = (metric["id"], point.get("test"), point.get("corner"), metric.get("unit"),
                      row["pre"].get("value"), row["post"].get("value"), row.get("delta_abs"), limits or None, status)
            lines.append("| " + " | ".join(map(cell, values)) + " |")
    else:
        lines.append("No paired pre/post measurements are available.")
        for title, metrics in (("Pre-Sim", summary["pre_metrics"]), ("Post-Sim", summary["post_metrics"])):
            if isinstance(metrics, dict) and metrics:
                lines.extend(["", f"## {title} metrics", "",
                              *(f"- {cell(name)} = {cell(value)}" for name, value in metrics.items())])
            elif metrics and all(isinstance(item, dict) and "measurements" in item for item in metrics):
                lines.extend(["", f"## {title} metrics", "", "| Test | Corner | Metric | Value | Unit |",
                              "|---|---|---|---:|---|"])
                for item in metrics:
                    for name, measurement in item["measurements"].items():
                        point = item["point"]
                        values = (point.get("test"), point.get("corner"), name, measurement.get("value"),
                                  measurement.get("unit"))
                        lines.append("| " + " | ".join(map(cell, values)) + " |")
    if summary["top_rc"]:
        lines.extend(["", "## Parasitic suspects", "", "| Metric | Corner | Rank | Subject | Method | Score | Coverage |",
                      "|---|---|---:|---|---|---:|---|"])
        for item in summary["top_rc"]:
            values = (item["metric_id"], item["point"].get("corner"), item["rank"], item["subject_id"],
                      item["method"], item["score"], item["coverage"])
            lines.append("| " + " | ".join(map(cell, values)) + " |")
    return "\n".join(lines) + "\n"


class SignoffBundle:
    def __init__(self, settings, lookup, run_id):
        self.settings = settings
        self.lookup = lookup
        self.run_dir = Path(settings.data_dir).resolve() / "runs" / identifier(run_id)
        self.path = self.run_dir / "signoff_bundle"

    def _copy(self, directory, name, ref):
        path = directory.joinpath(*relative_parts(name))
        path.parent.mkdir(parents=True, exist_ok=True)
        root = collected_artifact_root(self.settings, ref, lookup=self.lookup)
        with verified_artifact(root, ref) as source, path.open("xb") as output:
            shutil.copyfileobj(source, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        entry = _file_entry(directory, path)
        if (entry["bytes"], entry["sha256"]) != (ref["bytes"], ref["sha256"]):
            raise ValueError(f"Signoff artifact changed while copying {name}")
        return {**entry, "source": ref}

    @contextmanager
    def build(self, roles, documents, summary, audit):
        directory = Path(tempfile.mkdtemp(prefix=".signoff-bundle-", dir=self.run_dir))
        try:
            scope = {key: summary[key] for key in _SCOPE_FIELDS}
            sources = {name: roles[role] for role, name in ARTIFACT_NAMES.items() if role in roles}
            for stage in ("drc", "lvs"):
                if report := documents.get(f"{stage}_receipt", {}).get("report"):
                    sources[f"{stage}_report.txt"] = report
            if pex := documents.get("pex_manifest"):
                sources["DUT.pex.dspf"] = pex["netlist"]
                parent = Path(pex["netlist"]["path"]).parent
                for ref in pex.get("netlist_includes", []):
                    name = Path(ref["path"]).relative_to(parent).as_posix()
                    if name in sources or name in _GENERATED:
                        raise ValueError("DSPF sidecar conflicts with another bundle artifact")
                    sources[name] = ref
                for phase in pex["phases"]:
                    name = f"pex/{phase['phase']}.log"
                    if name in sources:
                        raise ValueError("PEX phase conflicts with another bundle artifact")
                    sources[name] = phase["log"]
                    for ref in phase["outputs"]:
                        if ref["kind"] == "pex_report":
                            if "pex_report.txt" in sources:
                                raise ValueError("PEX report conflicts with another bundle artifact")
                            sources["pex_report.txt"] = ref
            files = [self._copy(directory, name, ref) for name, ref in sorted(sources.items())]
            generated = {"pre_vs_post_summary.json": summary, "stage_decisions.json": audit}
            if "workspace_publish" in summary:
                generated["summary.json"] = summary
            for name, value in generated.items():
                path = directory / name
                _write_json(path, value)
                files.append(_file_entry(directory, path))
            markdown = directory / "pre_vs_post_summary.md"
            markdown.write_text(_markdown(summary), encoding="utf-8")
            files.append(_file_entry(directory, markdown))
            manifest = directory / "manifest.json"
            _write_json(manifest, {"schema_version": 1, "run_id": self.run_dir.name,
                                   "verification_status": summary["verification_status"],
                                   **scope,
                                   "files": sorted(files, key=lambda item: item["path"])})
            # Flush the complete generation before exposing it via the run's bundle path.
            for path in [*(directory / name for name in generated), markdown, manifest]:
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
            for path, _, _ in os.walk(directory, topdown=False):
                self._sync_directory(path)
            yield directory, {"path": str(self.path), "snapshot_path": str(directory),
                              "manifest": str(self.path / "manifest.json"),
                              "sha256": _file_entry(directory, manifest)["sha256"],
                              "artifact_count": len(files),
                              "artifacts": [{"path": item["path"], "status": "included"}
                                            for item in sorted(files, key=lambda item: item["path"])],
                              "verification_status": summary["verification_status"], **scope}
        finally:
            if not self.path.is_symlink() or os.readlink(self.path) != directory.name:
                shutil.rmtree(directory)

    @staticmethod
    def _sync_directory(path):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def publish(self, directory):
        pointer = directory / ".publish"
        pointer.symlink_to(directory.name, target_is_directory=True)
        os.replace(pointer, self.path)
        self._sync_directory(self.run_dir)
