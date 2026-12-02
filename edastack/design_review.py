"""Opt-in, offline design-review report export.

Report generation is intentionally disabled by default.  When enabled, the
exporter writes only the requested local formats and keeps every supplied
value escaped before it reaches HTML.  Image references are represented as
local path text so a report cannot fetch a remote resource or execute an
embedded payload.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html import escape as html_escape
from pathlib import Path
import re
from typing import Any, Callable, Iterable, Mapping, Sequence


@dataclass
class DesignReviewConfig:
    enabled: bool = False
    formats: tuple[str, ...] = ("markdown", "html")
    output_dir: str | Path | None = None
    report_name: str = "design_review"
    title: str = "Design Review"
    pdf_renderer: Callable[..., Any] | None = None
    overwrite: bool = True

    def __post_init__(self) -> None:
        self.formats = tuple(str(item).lower().lstrip(".") for item in self.formats)
        unsupported = set(self.formats) - {"markdown", "md", "html", "pdf"}
        if unsupported:
            raise ValueError(f"unsupported design-review format(s): {', '.join(sorted(unsupported))}")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", self.report_name):
            raise ValueError("report_name must be a simple filename stem")


def _as_config(config: DesignReviewConfig | Mapping[str, Any] | None) -> DesignReviewConfig:
    if config is None:
        return DesignReviewConfig()
    if isinstance(config, DesignReviewConfig):
        return config
    return DesignReviewConfig(**dict(config))


def _md(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", "<br>")


def _text(value: Any) -> str:
    return "—" if value is None else str(value)


def _rows(value: Any, *, key_name: str = "metric") -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        # A mapping with a row-shaped payload is one row.  Otherwise each
        # mapping key is a metric/device/corner row.
        row_keys = {"metric", "name", "device", "corner", "process", "pre_sim", "post_sim", "pvt_worst_case", "status"}
        if row_keys.intersection(value):
            return [dict(value)]
        result = []
        for key, item in value.items():
            if isinstance(item, Mapping):
                row = dict(item)
                row.setdefault(key_name, key)
            else:
                row = {key_name: key, "value": item}
            result.append(row)
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [dict(item) if isinstance(item, Mapping) else {key_name: index, "value": item} for index, item in enumerate(value)]
    return [{key_name: key_name, "value": value}]


def _status(value: Any) -> str:
    if isinstance(value, Mapping):
        return str(value.get("status", value.get("verification_status", value.get("passed", value.get("value", "not_evaluated")))))
    if isinstance(value, bool):
        return "passed" if value else "failed"
    return _text(value)


def _evidence_level(data: Mapping[str, Any]) -> str:
    """Resolve the strongest explicitly supplied evidence label."""
    direct = data.get("evidence_level")
    if direct:
        return str(direct)
    levels: list[str] = []
    for key in ("pvt_summary", "monte_carlo", "dc_op", "ams", "verification"):
        value = data.get(key)
        if isinstance(value, Mapping) and value.get("evidence_level"):
            levels.append(str(value["evidence_level"]))
    if levels and all(item == "native_spectre" for item in levels):
        return "native_spectre"
    return levels[0] if levels else "synthetic"


class DesignReviewExporter:
    def __init__(self, config: DesignReviewConfig | Mapping[str, Any] | None = None) -> None:
        self.config = _as_config(config)

    @staticmethod
    def _normalise_data(
        *,
        data: Mapping[str, Any] | None = None,
        spec_compliance: Any = None,
        pvt_summary: Any = None,
        monte_carlo: Any = None,
        dc_op: Any = None,
        signoff: Any = None,
        waveform_refs: Iterable[Any] | None = None,
        layout_refs: Iterable[Any] | None = None,
        artifacts: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = dict(data or {})
        if artifacts:
            result.update(artifacts)
        values = {
            "spec_compliance": spec_compliance,
            "pvt_summary": pvt_summary,
            "monte_carlo": monte_carlo,
            "dc_op": dc_op,
            "signoff": signoff,
            "waveform_refs": list(waveform_refs or ()),
            "layout_refs": list(layout_refs or ()),
        }
        aliases = {
            "spec_compliance": ("specs", "spec_table", "compliance"),
            "pvt_summary": ("pvt", "pvt_results", "verification_matrix"),
            "monte_carlo": ("mc", "monte_carlo_summary"),
            "dc_op": ("dc_health", "device_health", "op_health"),
            "signoff": ("signoff_summary", "physical_signoff", "drc_lvs_pex"),
            "waveform_refs": ("waveforms", "waveform_images"),
            "layout_refs": ("layouts", "layout_images"),
        }
        for key, value in values.items():
            if value is not None and (value != [] or key not in result):
                result[key] = value
            if key not in result:
                for alias in aliases[key]:
                    if alias in result:
                        result[key] = result[alias]
                        break
        return result

    @staticmethod
    def markdown(data: Mapping[str, Any], *, title: str = "Design Review") -> str:
        lines = [f"# {_md(title)}", "", "_Offline report generated by Analog Copilot._", "", f"evidence_level: {_md(_evidence_level(data))}", ""]
        specs = _rows(data.get("spec_compliance"), key_name="metric")
        lines.extend(["## Specification compliance", "", "| Metric | Pre-Sim | Post-Sim | PVT worst-case | Status |", "| --- | --- | --- | --- | --- |"])
        if specs:
            for row in specs:
                status = row.get("status", row.get("passed", "not_evaluated"))
                lines.append(f"| {_md(row.get('metric', row.get('name', '—')))} | {_md(row.get('pre_sim', row.get('pre-sim', '—')))} | {_md(row.get('post_sim', row.get('post-sim', '—')))} | {_md(row.get('pvt_worst_case', row.get('pvt', '—')))} | {_md(_status(status))} |")
        else:
            lines.append("| — | — | — | — | not_evaluated |")

        lines.extend(["", "## PVT corner and Monte Carlo summary", ""])
        pvt = data.get("pvt_summary")
        if isinstance(pvt, Mapping):
            lines.extend([f"- PVT status: **{_md(_status(pvt))}**", f"- evidence_level: {_md(pvt.get('evidence_level', _evidence_level(pvt)))}", f"- Planned corners: {_md(pvt.get('planned_corners', pvt.get('corner_count', '—')))}", f"- Recorded corners: {_md(pvt.get('recorded_corners', '—'))}"])
            corners = pvt.get("corners")
            if isinstance(corners, Sequence) and not isinstance(corners, (str, bytes, bytearray)):
                lines.extend(["", "| Process | Model section | VDD (V) | Temperature (°C) | Recorded | Metrics |", "| --- | --- | ---: | ---: | :---: | --- |"])
                for corner in corners:
                    if not isinstance(corner, Mapping):
                        continue
                    metrics = corner.get("metrics", {})
                    rendered_metrics = ", ".join(f"{_md(key)}={_md(value)}" for key, value in metrics.items()) if isinstance(metrics, Mapping) else _md(metrics)
                    lines.append(f"| {_md(corner.get('process_corner', corner.get('process', '—')))} | {_md(corner.get('model_corner', corner.get('model_section', '—')))} | {_md(corner.get('supply_v', corner.get('vdd_v', '—')))} | {_md(corner.get('temperature_c', corner.get('temperature', '—')))} | {_md(corner.get('recorded', '—'))} | {rendered_metrics or '—'} |")
            if pvt.get("specs"):
                lines.extend(["", "| PVT metric | Worst corner | Margin | Status |", "| --- | --- | ---: | --- |"])
                for metric, item in pvt["specs"].items():
                    item = item if isinstance(item, Mapping) else {"value": item}
                    lines.append(f"| {_md(metric)} | {_md(item.get('worst_case_corner'))} | {_md(item.get('margin'))} | {_md(item.get('status', 'not_evaluated'))} |")
        else:
            lines.append(f"- PVT status: **{_md(_status(pvt))}**")
        mc = data.get("monte_carlo")
        mc_rows = _rows(mc, key_name="metric")
        lines.extend(["", "### Monte Carlo", "", "| Metric | N | Mean | σ | Cp | Cpk | Projected yield | Status |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |"])
        if mc_rows:
            for row in mc_rows:
                lines.append(f"| {_md(row.get('metric', row.get('name', '—')))} | {_md(row.get('count', row.get('n', '—')))} | {_md(row.get('mean'))} | {_md(row.get('std', row.get('sigma')))} | {_md(row.get('cp'))} | {_md(row.get('cpk'))} | {_md(row.get('spec_yield', row.get('projected_yield')))} | {_md(_status(row))} |")
        else:
            lines.append("| — | — | — | — | — | — | — | not_evaluated |")

        lines.extend(["", "## DC operating-point health", "", "| Device | Classification | Vds margin | gm/Id | Power share | Noise | Alerts |", "| --- | --- | ---: | ---: | ---: | ---: | --- |"])
        health = data.get("dc_op") or {}
        health_rows = _rows(health.get("devices") if isinstance(health, Mapping) else health, key_name="device")
        if health_rows:
            for row in health_rows:
                alerts = row.get("alerts", "—")
                if isinstance(alerts, (list, tuple)):
                    alerts = ", ".join(map(str, alerts)) or "—"
                lines.append(f"| {_md(row.get('device', row.get('name', '—')))} | {_md(row.get('classification', row.get('region', '—')))} | {_md(row.get('vds_margin'))} | {_md(row.get('gm_id', row.get('gm/Id')))} | {_md(row.get('power_share_percent', row.get('power_share')))} | {_md(row.get('noise_contribution', row.get('noise')))} | {_md(alerts)} |")
        else:
            lines.append("| — | — | — | — | — | — | not_evaluated |")

        lines.extend(["", "## DRC / LVS / PEX signoff", "", "| Check | Status | Details |", "| --- | --- | --- |"])
        signoff_rows = _rows(data.get("signoff"), key_name="check")
        if signoff_rows:
            for row in signoff_rows:
                lines.append(f"| {_md(row.get('check', row.get('name', '—')))} | {_md(_status(row))} | {_md(row.get('details', row.get('summary', row.get('value', '—'))))} |")
        else:
            lines.append("| DRC/LVS/PEX | not_evaluated | — |")

        lines.extend(["", "## Waveform and layout references", ""])
        for label, key in (("Waveform", "waveform_refs"), ("Layout", "layout_refs")):
            refs = data.get(key) or []
            if isinstance(refs, (str, Path)):
                refs = [refs]
            lines.append(f"### {label}")
            if refs:
                lines.extend(f"- `{_md(reference)}`" for reference in refs)
            else:
                lines.append("- —")
        return "\n".join(lines) + "\n"

    @staticmethod
    def html(data: Mapping[str, Any], *, title: str = "Design Review") -> str:
        # Convert the markdown table content into a DOM using escaped text.
        # Keeping a single renderer prevents raw source values from becoming
        # markup in either output format.
        md = DesignReviewExporter.markdown(data, title=title)
        html_lines = [
            "<!doctype html>",
            '<html lang="en"><head><meta charset="utf-8">',
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\';">',
            f"<title>{html_escape(title, quote=True)}</title>",
            "<style>body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#18202a}table{border-collapse:collapse;width:100%;margin:1rem 0}th,td{border:1px solid #c5ccd5;padding:.4rem;text-align:left}th{background:#eef2f6}code{white-space:pre-wrap;overflow-wrap:anywhere}.status{font-weight:600}</style>",
            "</head><body>",
        ]
        # Render headings, paragraphs, bullets, and simple pipe tables.  Every
        # text fragment is escaped before being inserted into the DOM.
        in_table = False
        for line in md.splitlines():
            if not line:
                if in_table:
                    html_lines.append("</tbody></table>")
                    in_table = False
                continue
            if line.startswith("# "):
                html_lines.append(f"<h1>{html_escape(line[2:])}</h1>")
            elif line.startswith("## "):
                html_lines.append(f"<h2>{html_escape(line[3:])}</h2>")
            elif line.startswith("### "):
                html_lines.append(f"<h3>{html_escape(line[4:])}</h3>")
            elif line.startswith("| ") and line.endswith(" |"):
                cells = [cell.strip().replace("\\|", "|") for cell in line.strip("|").split("|")]
                if all(set(cell) <= {"-", ":", " "} for cell in cells):
                    continue
                tag = "th" if not in_table else "td"
                if not in_table:
                    html_lines.append("<table><thead><tr>" + "".join(f"<th>{html_escape(cell)}</th>" for cell in cells) + "</tr></thead><tbody>")
                    in_table = True
                else:
                    html_lines.append("<tr>" + "".join(f"<{tag}>{html_escape(cell)}</{tag}>" for cell in cells) + "</tr>")
            elif line.startswith("- "):
                html_lines.append(f"<p>{html_escape(line[2:])}</p>")
            elif line.startswith("_") and line.endswith("_"):
                html_lines.append(f"<p><em>{html_escape(line.strip("_"))}</em></p>")
            else:
                html_lines.append(f"<p>{html_escape(line)}</p>")
        if in_table:
            html_lines.append("</tbody></table>")
        html_lines.append("</body></html>")
        return "\n".join(html_lines) + "\n"

    def export(self, *, data: Mapping[str, Any] | None = None, output_dir: str | Path | None = None, **kwargs: Any) -> dict[str, Any]:
        config = self.config
        if not config.enabled:
            return {"enabled": False, "generated": []}
        payload = self._normalise_data(data=data, **kwargs)
        target_dir = Path(output_dir or config.output_dir or Path.cwd())
        target_dir.mkdir(parents=True, exist_ok=True)
        generated: list[str] = []
        reports: dict[str, str] = {}
        formats = ("markdown" if item == "md" else item for item in config.formats)
        for format_name in formats:
            if format_name == "markdown":
                content = self.markdown(payload, title=config.title)
                path = target_dir / f"{config.report_name}.md"
                path.write_text(content, encoding="utf-8")
                generated.append(str(path))
                reports["markdown"] = content
            elif format_name == "html":
                content = self.html(payload, title=config.title)
                path = target_dir / f"{config.report_name}.html"
                path.write_text(content, encoding="utf-8")
                generated.append(str(path))
                reports["html"] = content
            elif format_name == "pdf":
                pdf_path = target_dir / f"{config.report_name}.pdf"
                renderer = config.pdf_renderer
                if renderer is not None:
                    html_content = reports.get("html") or self.html(payload, title=config.title)
                    result = renderer(html_content, pdf_path)
                    actual = Path(result) if result else pdf_path
                    generated.append(str(actual))
        return {"enabled": True, "generated": generated, "reports": reports, "data": payload}


def export_design_review(config: DesignReviewConfig | Mapping[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    return DesignReviewExporter(config).export(**kwargs)


def generate_design_review(config: DesignReviewConfig | Mapping[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    return export_design_review(config, **kwargs)


DesignReview = DesignReviewExporter

