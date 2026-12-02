"""Offline contracts and view binding for hierarchical mixed-signal models.

This module intentionally keeps the contract independent of Virtuoso.  A
block can be described once, checked against Verilog-A, Verilog-AMS, Digital
Verilog, schematic, or extracted views, and then handed to a local open-source
simulator when one is installed.  Simulator execution is always explicit and
is reported as ``unavailable`` when the binary is absent.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
from typing import Any, Iterable, Mapping, Sequence


_DOMAINS = {"electrical", "logic", "wreal"}
_VIEW_TYPES = {"veriloga", "verilog-ams", "verilogams", "verilog", "digital", "schematic", "extracted", "calibre", "dspf"}
_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_$]*"


def _domain(value: Any) -> str:
    text = str(value or "electrical").strip().lower().replace("_", "-")
    aliases = {"va": "electrical", "analog": "electrical", "ams": "verilog-ams", "digital-verilog": "logic", "wire": "logic"}
    text = aliases.get(text, text)
    if text not in _DOMAINS:
        raise ValueError(f"unsupported port domain {value!r}")
    return text


@dataclass(frozen=True)
class ParameterRange:
    name: str
    minimum: float | None = None
    maximum: float | None = None
    default: float | str | None = None
    unit: str | None = None
    inclusive: bool = True

    def __post_init__(self) -> None:
        if not re.fullmatch(_IDENTIFIER, self.name):
            raise ValueError(f"invalid parameter name {self.name!r}")
        if self.minimum is not None and self.maximum is not None and float(self.minimum) > float(self.maximum):
            raise ValueError(f"parameter {self.name} has minimum greater than maximum")
        for value in (self.minimum, self.maximum, self.default):
            if isinstance(value, (int, float)) and not (-float("inf") < float(value) < float("inf")):
                raise ValueError(f"parameter {self.name} must be finite")

    def validate(self, value: Any) -> bool:
        if value is None:
            return self.default is not None
        if not isinstance(value, (int, float)):
            return True if self.minimum is None and self.maximum is None else False
        number = float(value)
        lower_ok = self.minimum is None or (number >= self.minimum if self.inclusive else number > self.minimum)
        upper_ok = self.maximum is None or (number <= self.maximum if self.inclusive else number < self.maximum)
        return lower_ok and upper_ok

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PortContract:
    name: str
    domain: str = "electrical"
    direction: str = "inout"
    optional: bool = False
    width: int = 1
    supply_sensitive: bool = False
    description: str = ""

    def __post_init__(self) -> None:
        if not re.fullmatch(_IDENTIFIER, self.name):
            raise ValueError(f"invalid port name {self.name!r}")
        object.__setattr__(self, "domain", _domain(self.domain))
        direction = str(self.direction).strip().lower()
        if direction not in {"input", "output", "inout"}:
            raise ValueError(f"unsupported port direction {self.direction!r}")
        object.__setattr__(self, "direction", direction)
        if int(self.width) < 1:
            raise ValueError("port width must be positive")
        object.__setattr__(self, "width", int(self.width))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_PORT_CONTRACT_FIELDS = frozenset({
    "name", "domain", "direction", "optional", "width", "supply_sensitive", "description",
})


def _coerce_port_mapping(mapping: Mapping[str, Any], *, fallback_name: str | None = None) -> PortContract:
    raw = dict(mapping)
    if "name" not in raw and fallback_name is not None:
        raw["name"] = fallback_name
    if not raw.get("domain") and raw.get("discipline") is not None:
        raw["domain"] = raw["discipline"]
    filtered = {key: value for key, value in raw.items() if key in _PORT_CONTRACT_FIELDS and value is not None}
    return PortContract(**filtered)


def _is_candidate_path_str(value: str) -> bool:
    if not value or len(value) > 1024:
        return False
    if "\n" in value or "\r" in value or "\x00" in value:
        return False
    if re.search(r"\b(?:module|macromodule|endmodule|analog\s+begin)\b|`include\b|ahdl_include\b", value):
        return False
    if any(len(part.encode("utf-8", errors="ignore")) > 255 for part in value.replace("\\", "/").split("/")):
        return False
    return True


def _existing_path(source: Any, *, file_only: bool = False) -> Path | None:
    if isinstance(source, Path):
        return source
    if not isinstance(source, str) or not _is_candidate_path_str(source):
        return None
    candidate = Path(source)
    try:
        ok = candidate.is_file() if file_only else candidate.exists()
    except OSError:
        return None
    return candidate if ok else None


@dataclass
class BlockContract:
    """Top-down interface and parameter contract for one hierarchical block."""

    name: str
    ports: Sequence[PortContract] | Mapping[str, Any] = field(default_factory=tuple)
    parameters: Sequence[ParameterRange] | Mapping[str, Any] = field(default_factory=tuple)
    supply_sensitivity: Mapping[str, Any] = field(default_factory=dict)
    views: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not re.fullmatch(_IDENTIFIER, self.name):
            raise ValueError(f"invalid block name {self.name!r}")
        self.ports = self._coerce_ports(self.ports)
        self.parameters = self._coerce_parameters(self.parameters)
        if len({item.name for item in self.ports}) != len(self.ports):
            raise ValueError("block contract contains duplicate port names")
        if len({item.name for item in self.parameters}) != len(self.parameters):
            raise ValueError("block contract contains duplicate parameter names")

    @staticmethod
    def _coerce_ports(value: Sequence[PortContract] | Mapping[str, Any]) -> tuple[PortContract, ...]:
        if isinstance(value, Mapping):
            items = []
            for name, spec in value.items():
                if isinstance(spec, PortContract):
                    items.append(spec)
                elif isinstance(spec, Mapping):
                    items.append(_coerce_port_mapping(spec, fallback_name=str(name)))
                else:
                    items.append(PortContract(name=str(name), domain=str(spec)))
            return tuple(items)
        return tuple(
            item if isinstance(item, PortContract)
            else (PortContract(name=item) if isinstance(item, str) else _coerce_port_mapping(item))
            for item in value
        )

    @staticmethod
    def _coerce_parameters(value: Sequence[ParameterRange] | Mapping[str, Any]) -> tuple[ParameterRange, ...]:
        if isinstance(value, Mapping):
            items = []
            for name, spec in value.items():
                if isinstance(spec, ParameterRange):
                    items.append(spec)
                elif isinstance(spec, Mapping):
                    items.append(ParameterRange(name=str(name), **dict(spec)))
                else:
                    items.append(ParameterRange(name=str(name), default=spec))
            return tuple(items)
        return tuple(item if isinstance(item, ParameterRange) else ParameterRange(**item) for item in value)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "BlockContract":
        raw_name = value.get("name") or value.get("block_name") or value.get("block")
        if raw_name is None:
            raise ValueError("block contract requires 'name' or 'block_name'")
        return cls(
            name=str(raw_name), ports=value.get("ports", ()), parameters=value.get("parameters", ()),
            supply_sensitivity=value.get("supply_sensitivity", value.get("supply", {})),
            views=value.get("views", {}), metadata=value.get("metadata", {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ports": [port.to_dict() for port in self.ports],
            "parameters": [parameter.to_dict() for parameter in self.parameters],
            "supply_sensitivity": dict(self.supply_sensitivity),
            "views": dict(self.views),
            "metadata": dict(self.metadata),
        }

    def validate_parameters(self, values: Mapping[str, Any]) -> dict[str, Any]:
        errors = []
        known = {item.name: item for item in self.parameters}
        for name, parameter in known.items():
            if name in values and not parameter.validate(values[name]):
                errors.append(f"parameter {name} is outside its declared range")
        unknown = sorted(set(values) - set(known))
        errors.extend(f"unknown parameter {name}" for name in unknown)
        return {"valid": not errors, "errors": errors}


@dataclass(frozen=True)
class ViewBinding:
    block: str
    view: str
    source: str | None = None
    module: str | None = None
    priority: int = 0
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _view_type(value: str | None, source: Any = None) -> str:
    text = str(value or "").strip().lower().replace("_", "-")
    if not text and (isinstance(source, Path) or (isinstance(source, str) and _is_candidate_path_str(source))):
        suffix = Path(source).suffix.lower()
        text = {".va": "veriloga", ".vams": "verilog-ams", ".v": "verilog"}.get(suffix, "")
    aliases = {"va": "veriloga", "ams": "verilog-ams", "vams": "verilog-ams", "digital": "verilog"}
    text = aliases.get(text, text)
    if text not in _VIEW_TYPES:
        raise ValueError(f"unsupported model view {value!r}")
    return text


def _source_text(source: Any) -> tuple[str, str | None]:
    path = _existing_path(source, file_only=False)
    if path is not None:
        return path.read_text(encoding="utf-8"), str(path)
    if isinstance(source, bytes):
        return source.decode("utf-8"), None
    if isinstance(source, str):
        return source, None
    raise TypeError("model view source must be text or a readable path")


def _strip_comments(source: str) -> str:
    source = re.sub(r"//[^\n]*", "", source)
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return source


def _split_identifiers(text: str) -> list[str]:
    return re.findall(rf"\b{_IDENTIFIER}\b", text)


_SENSITIVE_ROOTS = ("/etc", "/root", "/proc", "/sys", "/dev", "/boot", "/var/run")


def _extract_includes(text: str) -> list[str]:
    found: list[str] = []
    for match in re.finditer(r'(?:`include|ahdl_include)\s*(?:"([^"]+)"|\'([^\']+)\'|<([^>]+)>)', text, flags=re.I):
        target = next((group for group in match.groups() if group is not None), "")
        found.append(target.strip())
    return found


def _validate_include_path(
    include_target: str,
    *,
    base_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> str | None:
    """Reject path traversal, unauthorized absolute paths, and escaping symlinks."""
    raw = str(include_target or "").strip()
    if not raw:
        return "empty include path"
    if any(ch in raw for ch in ("\x00", "\n", "\r")):
        return f"include path contains control character: {raw!r}"
    norm = raw.replace("\\", "/")
    posix = PurePosixPath(norm)
    if ".." in posix.parts:
        return f"include path traversal rejected: {raw!r}"
    if norm.startswith("~"):
        return f"home-relative include path rejected: {raw!r}"
    allowed_roots: list[Path] = []
    if workspace_root is not None:
        allowed_roots.append(workspace_root.resolve())
    if base_dir is not None:
        resolved_base = base_dir.resolve()
        if resolved_base not in allowed_roots:
            allowed_roots.append(resolved_base)
    if posix.is_absolute() or Path(norm).is_absolute():
        lowered = norm.lower()
        if any(lowered == prefix or lowered.startswith(prefix + "/") for prefix in _SENSITIVE_ROOTS):
            return f"unauthorized absolute include path rejected: {raw!r}"
        if not allowed_roots:
            return f"unauthorized absolute include path rejected: {raw!r}"
        candidate = Path(norm)
        try:
            resolved = candidate.resolve()
        except OSError:
            return f"unauthorized absolute include path rejected: {raw!r}"
        if not any(resolved.is_relative_to(root) for root in allowed_roots):
            return f"unauthorized absolute include path outside workspace rejected: {raw!r}"
        if any(str(resolved).lower() == prefix or str(resolved).lower().startswith(prefix + "/") for prefix in _SENSITIVE_ROOTS):
            return f"unauthorized absolute include path rejected: {raw!r}"
        return None
    # Relative include: check for symlinks escaping workspace/base_dir when present on disk.
    check_roots = []
    if base_dir is not None:
        check_roots.append((base_dir, workspace_root.resolve() if workspace_root is not None else base_dir.resolve()))
    elif workspace_root is not None:
        check_roots.append((workspace_root, workspace_root.resolve()))
    for anchor, boundary in check_roots:
        anchor_abs = Path(os.path.abspath(os.fspath(anchor)))
        candidate = anchor_abs / Path(*posix.parts)
        # Walk each segment from anchor to candidate to detect symlink escapes.
        current = anchor_abs
        for part in posix.parts:
            if part in ("", "."):
                continue
            current = current / part
            if current.is_symlink():
                try:
                    resolved = current.resolve()
                except OSError:
                    return f"include symlink could not be resolved: {raw!r}"
                if not resolved.is_relative_to(boundary):
                    return f"include symlink escapes workspace: {raw!r}"
        if candidate.exists() or candidate.is_symlink():
            try:
                resolved = candidate.resolve()
            except OSError:
                return f"include path could not be resolved: {raw!r}"
            if not resolved.is_relative_to(boundary):
                return f"include path escapes workspace: {raw!r}"
    return None


def _parse_bus_width(text: str) -> int | None:
    match = re.search(r"\[\s*([+-]?\d+)\s*:\s*([+-]?\d+)\s*\]", text)
    if not match:
        return None
    msb = int(match.group(1))
    lsb = int(match.group(2))
    return abs(msb - lsb) + 1


def parse_view(
    source: Any,
    *,
    view_type: str | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Parse the lightweight syntax needed for contract and binding checks."""

    raw, path = _source_text(source)
    text = _strip_comments(raw)
    kind = _view_type(view_type, path or raw)
    module_match = re.search(rf"\b(?:module|macromodule)\s+({_IDENTIFIER})\s*(?:#\s*\([^;]*?\))?\s*\((.*?)\)\s*;", text, flags=re.S | re.I)
    errors: list[str] = []
    warnings: list[str] = []
    module = module_match.group(1) if module_match else None
    if not module_match and kind in {"veriloga", "verilog-ams", "verilog"}:
        errors.append("missing module declaration")
    ports: dict[str, dict[str, Any]] = {}
    disciplines: dict[str, str] = {}
    includes = _extract_includes(text)
    ws_root = Path(workspace_root).expanduser() if workspace_root is not None else None
    base_dir = Path(path).parent if path else ws_root
    if path and ws_root is not None:
        source_p = Path(path)
        if source_p.is_symlink() or not source_p.resolve().is_relative_to(ws_root.resolve()):
            errors.append(f"view source path escapes workspace: {path!r}")
    for inc in includes:
        inc_err = _validate_include_path(inc, base_dir=base_dir, workspace_root=ws_root)
        if inc_err:
            errors.append(inc_err)
    if kind in {"veriloga", "verilog-ams"} and not includes:
        warnings.append("no include/ahdl_include directive found")

    header_ports: set[str] = set()
    if module_match:
        header = module_match.group(2)
        for part in header.split(","):
            part = part.strip()
            if not part:
                continue
            direction_match = re.match(r"(input|output|inout)\b", part, flags=re.I)
            direction = direction_match.group(1).lower() if direction_match else None
            domain_match = re.search(r"\b(electrical|wreal|logic|wire|reg)\b", part, flags=re.I)
            width = _parse_bus_width(part)
            stripped_part = re.sub(r"\[[^]]+\]", " ", part)
            stripped_part = re.sub(r"\b(?:input|output|inout|wire|reg|logic|signed|unsigned|electrical|wreal|integer|real)\b", " ", stripped_part, flags=re.I)
            names = [name for name in _split_identifiers(stripped_part) if name != module]
            for name in names:
                header_ports.add(name)
                entry = ports.setdefault(name, {"name": name, "direction": "inout", "domain": "logic", "width": 1})
                if direction:
                    entry["direction"] = direction
                if domain_match:
                    entry["domain"] = _domain(domain_match.group(1))
                if width is not None:
                    entry["width"] = width

    # Parse non-ANSI body direction declarations without clobbering ANSI widths/domains.
    body_text = text[module_match.end():] if module_match else text
    for declaration in re.finditer(r"\b(input|output|inout)\b\s+([^;]+);", body_text, flags=re.I):
        direction = declaration.group(1).lower()
        raw_body = declaration.group(2)
        width = _parse_bus_width(raw_body)
        domain_match = re.search(r"\b(electrical|wreal|logic|wire|reg)\b", raw_body, flags=re.I)
        body = re.sub(r"\[[^]]+\]", " ", raw_body)
        body = re.sub(r"\b(?:wire|reg|logic|signed|unsigned|electrical|wreal|integer|real)\b", " ", body, flags=re.I)
        for name in _split_identifiers(body):
            if name.lower() in {"input", "output", "inout"}:
                continue
            entry = ports.setdefault(name, {"name": name, "direction": direction, "domain": "logic", "width": 1})
            entry["direction"] = direction
            if domain_match:
                entry["domain"] = _domain(domain_match.group(1))
            if width is not None:
                entry["width"] = width

    for declaration in re.finditer(r"\b(electrical|wreal|logic|wire)\b\s+([^;]+);", body_text, flags=re.I):
        domain = _domain(declaration.group(1))
        raw_body = declaration.group(2)
        width = _parse_bus_width(raw_body)
        body = re.sub(r"\[[^]]+\]", " ", raw_body)
        for name in _split_identifiers(body):
            disciplines[name] = domain
            # Only bind discipline/width to module ports when a module header exists,
            # so internal wires/nodes are not misclassified as undeclared extra ports.
            if not module_match or name in ports or name in header_ports:
                entry = ports.setdefault(name, {"name": name, "direction": "inout", "domain": domain, "width": 1})
                entry["domain"] = domain
                if width is not None:
                    entry["width"] = width
    if kind == "veriloga" and "disciplines.vams" not in " ".join(includes).lower() and not disciplines:
        warnings.append("no electrical discipline declaration found")
    if kind == "verilog" and any(value in {"electrical", "wreal"} for value in disciplines.values()):
        errors.append("digital Verilog view declares an analog discipline")
    if module and not re.search(rf"\bendmodule\b", text, flags=re.I):
        errors.append("missing endmodule")
    valid = not errors
    return {
        "valid": valid,
        "verification_status": "passed" if valid else "failed",
        "evidence_level": "behavioral",
        "errors": errors,
        "warnings": warnings,
        "view_type": kind,
        "path": path,
        "module": module,
        "ports": ports,
        "disciplines": disciplines,
        "includes": includes,
        "ahdl_includes": [item for item in re.findall(r"ahdl_include\s*[\"']([^\"']+)[\"']", text, flags=re.I)],
        "source": raw,
    }


parse_verilog_view = parse_view


def validate_veriloga(source: Any, contract: BlockContract | Mapping[str, Any] | None = None, *, workspace_root: str | Path | None = None) -> dict[str, Any]:
    """Validate a Verilog-A source and expose the include/discipline receipt."""

    return validate_view(source, contract, view_type="veriloga", workspace_root=workspace_root)


def validate_verilog_ams(source: Any, contract: BlockContract | Mapping[str, Any] | None = None, *, workspace_root: str | Path | None = None) -> dict[str, Any]:
    return validate_view(source, contract, view_type="verilog-ams", workspace_root=workspace_root)


def validate_digital_verilog(source: Any, contract: BlockContract | Mapping[str, Any] | None = None, *, workspace_root: str | Path | None = None) -> dict[str, Any]:
    return validate_view(source, contract, view_type="verilog", workspace_root=workspace_root)


def validate_ahdl_include(source: Any, *, required: bool = True, workspace_root: str | Path | None = None) -> dict[str, Any]:
    """Check Spectre ``ahdl_include`` statements without opening a simulator."""

    raw, path = _source_text(source)
    includes = re.findall(r"ahdl_include\s*[\"']([^\"']+)[\"']", _strip_comments(raw), flags=re.I)
    errors = [] if includes or not required else ["missing ahdl_include directive"]
    ws_root = Path(workspace_root).expanduser() if workspace_root is not None else None
    base_dir = Path(path).parent if path else ws_root
    for inc in includes:
        inc_err = _validate_include_path(inc, base_dir=base_dir, workspace_root=ws_root)
        if inc_err:
            errors.append(inc_err)
    return {"valid": not errors, "verification_status": "passed" if not errors else "failed", "evidence_level": "behavioral", "errors": errors, "includes": includes, "path": path}


def validate_view(
    source: Any,
    contract: BlockContract | Mapping[str, Any] | None = None,
    *,
    view_type: str | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    parsed = parse_view(source, view_type=view_type, workspace_root=workspace_root)
    if contract is not None:
        contract = contract if isinstance(contract, BlockContract) else BlockContract.from_dict(contract)
        if parsed.get("module") and parsed["module"] != contract.name:
            parsed["errors"].append(f"module {parsed['module']!r} does not match contract {contract.name!r}")
        expected = {port.name: port for port in contract.ports}
        actual = parsed["ports"]
        for name, port in expected.items():
            if name not in actual:
                if not port.optional:
                    parsed["errors"].append(f"missing contract port {name}")
                continue
            actual_port = actual[name]
            # A direction-less Verilog-A declaration gets its domain from the
            # discipline statement.  Digital defaults to logic.
            domain_compatible = actual_port.get("domain") == port.domain or (
                parsed.get("view_type") == "verilog" and port.domain == "electrical" and actual_port.get("domain") == "logic"
            )
            if not domain_compatible:
                parsed["errors"].append(f"port {name} domain {actual_port.get('domain')} != {port.domain}")
            elif actual_port.get("domain") != port.domain:
                parsed["warnings"].append(f"port {name} uses a logic abstraction for electrical contract domain")
            if actual_port.get("direction") != port.direction and actual_port.get("direction") != "inout":
                parsed["errors"].append(f"port {name} direction {actual_port.get('direction')} != {port.direction}")
            actual_width = int(actual_port.get("width", 1))
            if actual_width != port.width:
                parsed["errors"].append(f"port {name} width {actual_width} != {port.width}")
        unexpected = sorted(set(actual) - set(expected))
        parsed["errors"].extend(f"view has undeclared port {name}" for name in unexpected)
    parsed["valid"] = not parsed["errors"]
    parsed["verification_status"] = "passed" if parsed["valid"] else "failed"
    parsed["evidence_level"] = "behavioral"
    return parsed


def validate_model(source: Any, contract: BlockContract | Mapping[str, Any], *, view_type: str | None = None) -> bool:
    return bool(validate_view(source, contract, view_type=view_type)["valid"])


def _coerce_bindings(contract: BlockContract, views: Any) -> list[ViewBinding]:
    if views is None:
        views = contract.views
    bindings: list[ViewBinding] = []
    if isinstance(views, Mapping):
        for view, source in views.items():
            if isinstance(source, ViewBinding):
                bindings.append(source)
            elif isinstance(source, Mapping) and "source" in source:
                bindings.append(ViewBinding(block=contract.name, view=_view_type(str(view)), source=str(source["source"]), module=source.get("module"), priority=int(source.get("priority", 0)), enabled=bool(source.get("enabled", True))))
            else:
                bindings.append(ViewBinding(block=contract.name, view=_view_type(str(view), source), source=str(source) if source is not None else None))
        return bindings
    for item in views:
        if isinstance(item, ViewBinding):
            bindings.append(item)
        elif isinstance(item, Mapping):
            bindings.append(ViewBinding(block=str(item.get("block", contract.name)), view=_view_type(str(item["view"]), item.get("source")), source=item.get("source"), module=item.get("module"), priority=int(item.get("priority", 0)), enabled=bool(item.get("enabled", True))))
        else:
            bindings.append(ViewBinding(block=contract.name, view=_view_type(str(item)), source=None))
    return bindings


def bind_views(
    contract: BlockContract | Mapping[str, Any] | None,
    views: Any = None,
    *,
    preferred_view: str | None = None,
    view_order: Sequence[str] = ("veriloga", "verilog-ams", "verilog", "schematic", "extracted", "calibre", "dspf"),
    workspace_root: str | Path | None = None,
    lib: str | None = None,
    cell: str | None = None,
) -> dict[str, Any]:
    if contract is None:
        if cell is None or not str(cell).strip():
            raise ValueError("contract (or cell) is required for view binding")
        contract = BlockContract(name=str(cell).strip())
    elif isinstance(contract, Mapping):
        contract_map = dict(contract)
        if not any(contract_map.get(key) for key in ("name", "block_name", "block")) and cell is not None and str(cell).strip():
            contract_map["name"] = str(cell).strip()
        contract = BlockContract.from_dict(contract_map)
    bindings = _coerce_bindings(contract, views)
    parsed: dict[str, Any] = {}
    errors: list[str] = []
    for binding in bindings:
        if not binding.enabled:
            continue
        if binding.source is None or binding.view in {"schematic", "extracted", "calibre", "dspf"}:
            parsed[binding.view] = {"valid": True, "view_type": binding.view, "module": binding.module or cell or contract.name, "ports": {port.name: port.to_dict() for port in contract.ports}, "source": binding.source}
            continue
        result = validate_view(binding.source, contract, view_type=binding.view, workspace_root=workspace_root)
        parsed[binding.view] = result
        if not result["valid"]:
            errors.extend(f"{binding.view}: {error}" for error in result["errors"])
    available = [binding.view for binding in bindings if binding.enabled]
    ordered = sorted(available, key=lambda value: (view_order.index(value) if value in view_order else len(view_order), value))
    selected = _view_type(preferred_view) if preferred_view else (ordered[0] if ordered else None)
    if selected and selected not in available:
        errors.append(f"preferred view {selected} is not available")
    valid = not errors
    payload: dict[str, Any] = {
        "valid": valid,
        "verification_status": "passed" if valid else "failed",
        "evidence_level": "behavioral",
        "errors": errors,
        "block": contract.name,
        "contract": contract.to_dict(),
        "bindings": [binding.to_dict() for binding in bindings],
        "views": parsed,
        "available_views": ordered,
        "selected_view": selected,
        "view_order": list(view_order),
    }
    if lib is not None:
        payload["lib"] = str(lib)
    if cell is not None:
        payload["cell"] = str(cell)
    if lib is not None or cell is not None:
        meta = dict(payload["contract"].get("metadata") or {})
        if lib is not None:
            meta.setdefault("lib", str(lib))
        if cell is not None:
            meta.setdefault("cell", str(cell))
        payload["contract"]["metadata"] = meta
        payload["metadata"] = meta
    return payload


validate_binding = bind_views
bind_model_views = bind_views


def generate_view_list(
    contract: BlockContract | Mapping[str, Any] | str,
    views: Sequence[str] | Mapping[str, Any] | None = None,
    *,
    view_order: Sequence[str] = ("veriloga", "verilog-ams", "verilog", "schematic", "extracted", "calibre", "dspf"),
) -> str:
    name = contract.name if isinstance(contract, BlockContract) else (str(contract["name"]) if isinstance(contract, Mapping) else str(contract))
    if views is None:
        views = ("veriloga", "verilog-ams", "verilog", "schematic", "extracted")
    available = list(views.keys()) if isinstance(views, Mapping) else list(views)
    available = [_view_type(item) for item in available]
    ordered = sorted(dict.fromkeys(available), key=lambda value: (view_order.index(value) if value in view_order else len(view_order), value))
    lines = [f"viewList {name}", *[f"  {item}" for item in ordered], "end"]
    return "\n".join(lines) + "\n"


def generate_config(
    contract: BlockContract | Mapping[str, Any] | str,
    bindings: Mapping[str, Any] | Sequence[str] | None = None,
    *,
    switch_views: Mapping[str, str] | None = None,
    view_order: Sequence[str] = ("veriloga", "verilog-ams", "verilog", "schematic", "extracted", "calibre", "dspf"),
    **kwargs: Any,
) -> dict[str, Any]:
    if "view_switches" in kwargs and switch_views is None:
        switch_views = kwargs.pop("view_switches")
    if kwargs:
        raise TypeError(f"unexpected config arguments: {', '.join(sorted(kwargs))}")
    name = contract.name if isinstance(contract, BlockContract) else (str(contract["name"]) if isinstance(contract, Mapping) else str(contract))
    if bindings is None:
        bindings = {view: None for view in ("veriloga", "schematic", "extracted")}
    views = list(bindings.keys()) if isinstance(bindings, Mapping) else list(bindings)
    view_list = generate_view_list(name, views, view_order=view_order)
    switches = dict(switch_views or {})
    descriptor = {
        "cell": name,
        "view_list": [line.strip() for line in view_list.splitlines()[1:-1]],
        "switch_views": switches,
        "bindings": dict(bindings) if isinstance(bindings, Mapping) else {str(item): None for item in bindings},
    }
    lines = [f"config {name}", f"  cell {name}", "  view_list " + " ".join(descriptor["view_list"])]
    if switches:
        lines.append("  switches " + " ".join(f"{block}:{view}" for block, view in switches.items()))
    lines.append("endconfig")
    descriptor["text"] = "\n".join(lines) + "\n"
    return descriptor


def generate_view_switch_descriptor(
    block_views: Mapping[str, str],
    *,
    view_order: Sequence[str] = ("veriloga", "verilog-ams", "verilog", "schematic", "extracted", "calibre", "dspf"),
) -> dict[str, Any]:
    """Return a serialisable hierarchy switch map for a config generator."""

    switches = {str(block): _view_type(str(view)) for block, view in block_views.items()}
    return {
        "switches": switches,
        "view_order": list(view_order),
        "text": " ".join(f"{block}:{view}" for block, view in switches.items()),
    }


generate_hierarchical_config = generate_config


def _materialise_source(source: Any, suffix: str, directory: Path) -> Path:
    existing = _existing_path(source, file_only=False)
    if existing is not None:
        return existing
    path = directory / f"source{suffix}"
    path.write_text(str(source), encoding="utf-8")
    return path


def _copy_or_write_source(source: Any, destination: Path) -> Path:
    """Materialise a source under an isolated co-simulation directory."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_path = _existing_path(source, file_only=True)
    if source_path is not None:
        if source_path.resolve() != destination.resolve():
            shutil.copy2(source_path, destination)
        return destination
    destination.write_text(str(source), encoding="utf-8")
    return destination


def _spectre_include_line(item: Any) -> str:
    if isinstance(item, Mapping):
        model_file = item.get("model_file", item.get("path", item.get("file")))
        section = item.get("section")
    else:
        model_file, section = item, None
    if not model_file:
        raise ValueError("Spectre model include requires a model_file/path")
    path = Path(str(model_file)).expanduser()
    if not path.is_absolute():
        path = path.resolve()
    if any(char in str(path) for char in '"\n\r\t'):
        raise ValueError("Spectre model path contains a forbidden character")
    return f'include "{path}"' + (f" section={section}" if section else "")


def build_spectre_va_cosim_deck(
    va_source: Any,
    transistor_netlist: Any | None = None,
    *,
    output_dir: str | Path | None = None,
    model_includes: Sequence[Any] = (),
    model_file: str | Path | None = None,
    model_section: str | None = None,
    deck_name: str = "va_cosim.scs",
    va_name: str | None = None,
    ahdl_lib_dir: str | Path | None = None,
    spectre_binary: str | Path | None = None,
    run: bool = False,
    execute_live: bool = False,
    ssh_host: str | None = None,
    timeout: float = 120.0,
    extra_args: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    analysis: str | Sequence[str] = "tran tran stop=1u",
) -> dict[str, Any]:
    """Build and optionally run an isolated Spectre Verilog-A co-simulation.

    The helper copies the ``.va`` source and any inline transistor deck into a
    private directory, points Spectre at a private ``-ahdllibdir``, and sets
    ``CDS_AHDLCMI_ENABLE=YES``.  It never reuses Cadence's shared AHDL cache,
    which avoids stale compiler locks and host-specific GCC paths.
    """
    if not isinstance(deck_name, str) or not deck_name or Path(deck_name).name != deck_name or Path(deck_name).suffix.lower() != ".scs":
        raise ValueError("deck_name must be a simple .scs filename")
    if not isinstance(timeout, (int, float)) or float(timeout) <= 0:
        raise ValueError("timeout must be positive")
    if output_dir is None:
        root = Path(tempfile.mkdtemp(prefix="edastack-spectre-va-"))
        temporary = True
    else:
        root = Path(output_dir).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        temporary = False
    root = root.resolve()
    ahdl = Path(ahdl_lib_dir).expanduser() if ahdl_lib_dir is not None else root / "ahdl"
    if not ahdl.is_absolute():
        ahdl = (root / ahdl).resolve()
    ahdl.mkdir(parents=True, exist_ok=True)
    source_path = _existing_path(va_source, file_only=True)
    source_suffix = source_path.suffix.lower() if source_path else ".va"
    if source_suffix not in {".va", ".vams", ".sv"}:
        raise ValueError("va_source must be a .va/.vams source or inline text")
    target_name = va_name or (source_path.name if source_path else "model.va")
    if Path(target_name).name != target_name or Path(target_name).suffix.lower() not in {".va", ".vams", ".sv"}:
        raise ValueError("va_name must be a simple .va/.vams/.sv filename")
    va_path = _copy_or_write_source(va_source, root / target_name)
    va_text = va_path.read_text(encoding="utf-8")
    va_base_dir = source_path.parent if source_path is not None else root
    for inc in _extract_includes(_strip_comments(va_text)):
        inc_err = _validate_include_path(inc, base_dir=va_base_dir)
        if inc_err:
            raise ValueError(inc_err)

    include_items = list(model_includes)
    if model_file is not None:
        include_items.append({"model_file": model_file, "section": model_section})
    include_lines = [_spectre_include_line(item) for item in include_items]
    if transistor_netlist is not None:
        existing_transistor = _existing_path(transistor_netlist, file_only=True)
        if existing_transistor is not None:
            transistor_path = existing_transistor.expanduser().resolve()
        else:
            transistor_path = _copy_or_write_source(transistor_netlist, root / "transistor.scs")
        include_lines.append(_spectre_include_line(transistor_path))

    deck_lines = [
        "simulator lang=spectre",
        "// Spectre 26.1 Verilog-A co-simulation",
        "// CDS_AHDLCMI_ENABLE=YES",
        f'ahdl_include "{va_path}"',
        *include_lines,
    ]
    if isinstance(analysis, str):
        analyses = (analysis,)
    else:
        analyses = tuple(str(item) for item in analysis)
    deck_lines.extend(item.rstrip("\n") for item in analyses if item.strip())
    deck_path = root / deck_name
    deck_path.write_text("\n".join(deck_lines).rstrip() + "\n", encoding="utf-8")

    runtime_env = dict(os.environ if env is None else env)
    runtime_env["CDS_AHDLCMI_ENABLE"] = "YES"
    binary = str(spectre_binary) if spectre_binary is not None else (shutil.which("spectre") or "spectre")
    command = [binary, "-ahdllibdir", str(ahdl), *[str(item) for item in extra_args], str(deck_path)]
    compiler_paths = {name: shutil.which(name, path=runtime_env.get("PATH")) for name in ("gcc", "g++")}
    result: dict[str, Any] = {
        "status": "not_run",
        "verification_status": "not_run",
        "available": bool(shutil.which(binary) or Path(binary).is_file()),
        "temporary": temporary,
        "output_dir": str(root),
        "deck": str(deck_path),
        "va_source": str(va_path),
        "ahdl_lib_dir": str(ahdl),
        "command": command,
        "env": {"CDS_AHDLCMI_ENABLE": runtime_env["CDS_AHDLCMI_ENABLE"]},
        "compiler_paths": compiler_paths,
        "evidence_level": "behavioral",
    }
    if execute_live:
        from .host_target import resolve_default_spectre_host
        from .verification_matrix import _remote_spectre_run

        resolved_host = resolve_default_spectre_host(ssh_host)
        # The local builder remains the source of truth for the deck.  Remote
        # execution stages its referenced source files beside the deck and
        # uses a host-local AHDL cache under the private run directory.
        remote_deck = deck_path.read_text(encoding="utf-8")
        remote_deck = remote_deck.replace(str(root) + "/", "")
        staged_files: dict[str, str] = {va_path.name: va_path.read_text(encoding="utf-8")}
        if transistor_netlist is not None:
            transistor_local = root / "transistor.scs"
            if transistor_local.is_file():
                staged_files[transistor_local.name] = transistor_local.read_text(encoding="utf-8")
        bridge = _remote_spectre_run(
            remote_deck,
            kind="ams",
            ssh_host=resolved_host,
            timeout=float(timeout),
            extra_args=("-ahdllibdir", "ahdl"),
            files=staged_files,
            env={"CDS_AHDLCMI_ENABLE": "YES"},
        )
        result.update(
            status="passed" if bridge.get("status") == "passed" else "failed",
            verification_status="passed" if bridge.get("status") == "passed" else "failed",
            evidence_level="behavioral",
            simulator_backend="spectre",
            ssh_host=resolved_host,
            remote_dir=bridge.get("remote_dir"),
            returncode=bridge.get("returncode"),
            stdout=bridge.get("stdout", ""),
            stderr=bridge.get("stderr", ""),
            log_summary=bridge.get("stderr", "") or bridge.get("stdout", ""),
            error="; ".join(bridge.get("errors", [])) if bridge.get("errors") else None,
        )
        return result
    if not run:
        return result
    if not result["available"]:
        result.update(status="unavailable", verification_status="not_evaluated", reason="spectre not found")
        return result
    try:
        completed = subprocess.run(command, text=True, capture_output=True, timeout=float(timeout), env=runtime_env, check=False)
    except subprocess.TimeoutExpired as exc:
        result.update(status="failed", verification_status="failed", reason="timeout", stdout=exc.stdout or "", stderr=exc.stderr or "")
        return result
    result.update(
        status="passed" if completed.returncode == 0 else "failed",
        verification_status="passed" if completed.returncode == 0 else "failed",
        evidence_level="behavioral",
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )
    return result


def run_spectre_va_cosim(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run an isolated Spectre Verilog-A deck through the same builder."""
    kwargs["run"] = True
    return build_spectre_va_cosim_deck(*args, **kwargs)


build_va_cosim_deck = build_spectre_va_cosim_deck


def run_ngspice(source: Any, *, timeout: float = 30, args: Sequence[str] = ()) -> dict[str, Any]:
    """Run a local batch ngspice netlist and return its captured receipt."""

    ngspice = shutil.which("ngspice")
    if not ngspice:
        return {"available": False, "status": "unavailable", "verification_status": "unavailable", "reason": "ngspice not found"}
    with tempfile.TemporaryDirectory(prefix="edastack-ngspice-") as temp:
        directory = Path(temp)
        netlist = _materialise_source(source, ".cir", directory)
        command = [ngspice, "-b", *map(str, args), str(netlist)]
        try:
            result = subprocess.run(command, text=True, capture_output=True, timeout=float(timeout), check=False)
            return {"available": True, "status": "passed" if result.returncode == 0 else "failed", "verification_status": "passed" if result.returncode == 0 else "failed", "returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr, "command": command}
        except subprocess.TimeoutExpired as exc:
            return {"available": True, "status": "failed", "verification_status": "failed", "reason": "timeout", "stdout": exc.stdout or "", "stderr": exc.stderr or "", "command": command}


run_ngspice_simulation = run_ngspice


def run_closed_loop(
    *,
    digital_source: Any | None = None,
    digital_testbench: Any | None = None,
    analog_source: Any | None = None,
    timeout: float = 30,
    execute_live: bool = False,
    ssh_host: str | None = None,
    va_source: Any | None = None,
    transistor_netlist: Any | None = None,
    model_includes: Sequence[Any] = (),
    model_file: str | Path | None = None,
    model_section: str | None = None,
    output_dir: str | Path | None = None,
    ahdl_lib_dir: str | Path | None = None,
    spectre_binary: str | Path | None = None,
    extra_args: Sequence[str] = (),
    **kwargs: Any,
) -> dict[str, Any]:
    if digital_source is None:
        digital_source = kwargs.pop("digital", kwargs.pop("verilog", None))
    if digital_testbench is None:
        digital_testbench = kwargs.pop("testbench", None)
    if analog_source is None:
        analog_source = kwargs.pop("analog", kwargs.pop("spice", None))
    if execute_live:
        if va_source is None:
            va_source = kwargs.pop("veriloga", kwargs.pop("va", None))
        if va_source is None:
            return {
                "status": "failed",
                "verification_status": "failed",
                "evidence_level": "behavioral",
                "reason": "va_source is required for execute_live AMS smoke",
            }
        native = build_spectre_va_cosim_deck(
            va_source,
            transistor_netlist,
            output_dir=output_dir,
            model_includes=model_includes,
            model_file=model_file,
            model_section=model_section,
            ahdl_lib_dir=ahdl_lib_dir,
            spectre_binary=spectre_binary,
            extra_args=extra_args,
            execute_live=True,
            ssh_host=ssh_host,
            timeout=timeout,
        )
        return {
            "status": native.get("status", "failed"),
            "verification_status": native.get("verification_status", native.get("status", "failed")),
            "evidence_level": "behavioral",
            "spectre": native,
        }
    if kwargs:
        raise TypeError(f"unexpected closed-loop arguments: {', '.join(sorted(kwargs))}")
    results: dict[str, Any] = {}
    if digital_source is not None:
        results["digital"] = {
            "available": False,
            "status": "unavailable",
            "verification_status": "unavailable",
            "reason": "Local digital Verilog simulator is not bundled; use ngspice or Spectre Verilog-A co-simulation.",
        }
    if analog_source is not None:
        results["ngspice"] = run_ngspice(analog_source, timeout=timeout)
    statuses = [item.get("status") for item in results.values()]
    overall = "passed" if statuses and all(status == "passed" for status in statuses) else ("unavailable" if not statuses or all(status == "unavailable" for status in statuses) else "failed")
    verification = "passed" if overall == "passed" else ("not_evaluated" if overall == "unavailable" else "failed")
    return {"status": overall, "verification_status": verification, "evidence_level": "behavioral", "results": results}


def closed_loop_verify(**kwargs: Any) -> dict[str, Any]:
    return run_closed_loop(**kwargs)


def ams_smoke(**kwargs: Any) -> dict[str, Any]:
    """Compatibility entrypoint used by v1.5 callers and direct tests."""
    return run_closed_loop(**kwargs)


MixedSignalContract = BlockContract
AMSContract = BlockContract
ModelPort = PortContract

