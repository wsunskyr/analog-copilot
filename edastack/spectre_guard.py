"""Accuracy checks for Spectre option maps, generated SKILL and frozen netlists."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal, DecimalException
from io import StringIO
import math
import re


_LIMITS = {"reltol": "1e-3", "vabstol": "1e-6", "iabstol": "1e-12", "gmin": "1e-12", "cmin": "0"}
_SPICE_ALIASES = {"abstol": "iabstol", "vntol": "vabstol"}
_OPTIONS = "|".join((*_LIMITS, *_SPICE_ALIASES, "method", "checklimitdest"))
_NUMBER = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([A-Za-z]*)")
_SPECTRE_SCALE = dict(zip("afpnumkMGTP", (-18, -15, -12, -9, -6, -3, 3, 6, 9, 12, 15)))
_SPICE_SCALE = {**_SPECTRE_SCALE, "meg": 6}
_CONTEXT = re.compile(
    r"^(?:\.(?:options?|opt|tran|ac|dc)|options|"
    r"[^\s()]+\s+(?:\([^()]*\)\s+)?"
    r"(?:options|tran|ac|dc|noise|stb|xf|pz|sp|dcmatch|pss|pac|pnoise|envlp))(?=\s|$)", re.I,
)
_QUOTED = r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'"""
_COMMENTS = re.compile(_QUOTED + r"|//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)")
_SPICE_COMMENT = re.compile(_QUOTED + r"|(?P<comment>(?<!\S)[$;].*)")
_CDL_COMMENT = re.compile(_QUOTED + r"|(?P<comment>(?<!\S)(?:;|\$(?![A-Za-z_]\w*\s*=)).*)")
_LANGUAGE = re.compile(r"simulator\s+lang\s*=\s*(spectre|spice)", re.I)
_ASSIGNMENT = re.compile(
    _QUOTED + r"|(?<![\w?.])(?P<name>[A-Za-z_]\w*)\s*=(?!=)\s*",
)
_SKILL_OPTION = re.compile(
    rf'''(?:\b(?:list|option|ocnSetVal|simulatorOptions)\s*\(|(?<![\w)])\(|\?)'''
    rf'''\s*(?:"(?P<quoted>{_OPTIONS})"|'?(?P<symbol>{_OPTIONS}))\s+'''
    rf'''(?P<value>{_QUOTED}|[^\s()]+|\()''', re.I,
)
_SKILL_TEXT = re.compile(r'"(?:\\.|[^"\\])*"|;[^\n]*')
_NAME = re.compile(rf"\b(?:{_OPTIONS})\b", re.I)


class SpectreRedlineError(ValueError):
    def __init__(self, violations: Iterable[dict]):
        self.data = {"redline_violations": list(violations)}
        values = [f"{v['parameter']}={v['observed']} ({v['source']})" for v in self.data["redline_violations"]]
        super().__init__("Spectre accuracy redline: " + ", ".join(values[:8]))


def require_accuracy(violations: list[dict]) -> None:
    if violations:
        raise SpectreRedlineError(violations)


def _literal(value: object) -> str:
    text = str(value).strip()
    if len(text) >= 2 and text[0] in ('"', "'") and text[0] == text[-1]:
        return text[1:-1].strip()
    return text


def netlist_number(text: str, *, spice: bool = False) -> Decimal:
    """Parse an exact literal with the selected simulator's scale factors."""
    match = _NUMBER.fullmatch(text)
    if not match or len(text) > 80:
        raise ValueError("expected a literal number")
    digits, suffix = match.groups()
    if spice:
        suffix = suffix.lower()
    scale = (_SPICE_SCALE if spice else _SPECTRE_SCALE)[suffix] if suffix else 0
    number = Decimal(digits).as_tuple()
    return Decimal((number.sign, number.digits, number.exponent + scale))


def _violation(name: str, observed: object, source: str, *, spice: bool = False,
               allow_cmin: bool = False) -> dict | None:
    name = name.lower()
    if spice:
        name = _SPICE_ALIASES.get(name, name)
    value = _literal(observed)
    if name in _LIMITS:
        limit = _LIMITS[name]
        try:
            number = netlist_number(value, spice=spice)
        except (DecimalException, KeyError, ValueError):
            reason = "Option must use a verifiable literal with a supported engineering suffix"
        else:
            if 0 <= number and (number <= Decimal(limit) or name == "cmin" and allow_cmin):
                return None
            reason = ("Positive cmin requires explicit authorization" if name == "cmin" and number > 0
                      else "Value is outside the permitted accuracy range")
    elif name == "method":
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", value) and value.casefold() != "euler":
            return None
        limit, reason = "non-euler", "A literal integration method other than Euler is required"
    elif name == "checklimitdest":
        if value.casefold() in {"psf", "file", "logfile", "sqldb", "both"}:
            return None
        limit, reason = "psf, file, logfile, sqldb, or both", "Checklimit diagnostics need a retained output destination"
    else:
        return None
    scalar = type(observed) is int or type(observed) is float and math.isfinite(observed)
    return {"parameter": name, "observed": observed if scalar else str(observed),
            "limit": limit, "source": source, "reason": reason}


def _assignments(fragment: str):
    assignments = [match for match in _ASSIGNMENT.finditer(fragment) if match["name"]]
    for index, match in enumerate(assignments):
        end = assignments[index + 1].start() if index + 1 < len(assignments) else len(fragment)
        yield match["name"], fragment[match.end():end].strip().removesuffix("}").rstrip()


def _check_pairs(pairs, source: str, **context) -> list[dict]:
    return [violation for name, value in pairs if (violation := _violation(name, value, source, **context))]


def option_violations(options: Mapping, source: str, *, allow_cmin: bool = False) -> list[dict]:
    """Check declared options and any literal raw simulator fragments in their values."""
    violations = _check_pairs(options.items(), source, allow_cmin=allow_cmin)
    for name, value in options.items():
        if not _NAME.fullmatch(name) and isinstance(value, str) and _NAME.search(value):
            violations.extend(netlist_violations(value, f"{source}.{name}", allow_cmin=allow_cmin, fragment=True))
    return violations


def logical_netlist_lines(text: str, *, cdl: bool = False):
    """Yield uncommented logical statements, including Spectre and SPICE continuations."""
    def uncomment(match):
        part = match[0]
        if part.startswith("/*") and not part.endswith("*/"):
            raise ValueError("Unclosed Spectre block comment")
        if part.startswith(("/*", "//")):
            return " " + "\n" * part.count("\n")
        return part

    pending = ""
    continued = False
    spice = cdl
    inline_comment = _CDL_COMMENT if cdl else _SPICE_COMMENT
    for raw in StringIO(_COMMENTS.sub(uncomment, text)):
        line = raw.strip()
        if not line or line.startswith("*"):
            continue
        plus = line.startswith("+") and bool(pending) and not continued
        spice_continuation = pending.startswith(".") and (continued or plus or line.startswith(("$", ";")))
        if spice or line.startswith(".") or spice_continuation:
            line = inline_comment.sub(lambda match: "" if match["comment"] else match[0], line).rstrip()
            if not line or line == "+":
                continue
        if pending and not (continued or plus):
            yield pending
            pending = ""
        if plus:
            line = line[1:].lstrip()
        continued = line.endswith("\\")
        line = line[:-1].rstrip() if continued else line
        pending = f"{pending} {line}" if pending else line
        if len(pending) > 65536:
            raise ValueError("Spectre logical line exceeds bound")
        language = _LANGUAGE.fullmatch(pending)
        if language and not continued:
            spice = cdl or language[1].lower() == "spice"
    if continued:
        raise ValueError("Incomplete Spectre continuation")
    if pending:
        yield pending


def selected_netlist_lines(text: str, section: str | None):
    """Yield the statements active for an explicit Spectre include section."""
    lines = logical_netlist_lines(text)
    if section is None:
        yield from lines
        return
    active = None
    defined = set()
    for line in lines:
        start = re.fullmatch(r"(?:section|\.lib)\s+([\w.-]+)", line, re.I)
        end = re.fullmatch(r"(?:endsection|\.endl)(?:\s+([\w.-]+))?", line, re.I)
        if start:
            name = start[1]
            if active is not None or name in defined:
                raise ValueError("Nested or repeated Spectre library section")
            defined.add(name)
            active = name
        elif end:
            if active is None or end[1] not in (None, active):
                raise ValueError("Unmatched Spectre section terminator")
            active = None
        elif active is None or active == section:
            yield line
    if active is not None or defined and section not in defined:
        raise ValueError("The selected Spectre section is missing or incomplete")


def netlist_violations(text: str, source: str, *, allow_cmin: bool = False, fragment: bool = False,
                       section: str | None = None) -> list[dict]:
    """Check simulator option/analysis statements while leaving circuit parameters and devices alone."""
    violations = []
    spice = False
    for line in selected_netlist_lines(text, section):
        language = _LANGUAGE.fullmatch(line)
        if language:
            spice = language[1].lower() == "spice"
            continue
        context = _CONTEXT.match(line)
        if context or fragment:
            values = line[context.end():] if context else line
            violations.extend(_check_pairs(_assignments(values), source, spice=spice or line.startswith("."),
                                           allow_cmin=allow_cmin))
    return violations


def skill_violations(skill: str, source: str) -> list[dict]:
    """Check literal option pairs and raw option text in generated SKILL."""
    skill = _SKILL_TEXT.sub(lambda match: "" if match[0].startswith(";") else match[0], skill)
    pairs = ((m["quoted"] or m["symbol"], _literal(m["value"])) for m in _SKILL_OPTION.finditer(skill))
    violations = _check_pairs(pairs, source)
    for match in _SKILL_TEXT.finditer(skill):
        literal = _literal(match[0])
        if "=" in literal and _NAME.search(literal):
            violations.extend(netlist_violations(literal, source, fragment=True))
    return violations
