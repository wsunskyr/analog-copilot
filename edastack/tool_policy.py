"""Injectable local capability policy; authentication belongs to the caller."""
import os
import re
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from typing import Callable


_RAW_SKILL_FIELDS = {
    "mcp_vb__evaluate": "expr", "mcp_vb__skill_eval": "expr",
    "virtuoso_skill": "script", "virtuoso_skill_interpreter": "code",
    "virtuoso_execute_shortcut": "command",
    "mcp_vb__load_file": None, "mcp_vb__skill_load": None,
}
STAGE_DISCOVERY_TOOLS = frozenset({
    "mcp_vb__list_libraries", "mcp_vb__list_cells", "mcp_vb__status",
    "mcp_vb__describe_skill", "mcp_vb__lookup_skill", "mcp_vb__search_docs",
    "virtuoso_query", "virtuoso_status", "virtuoso_session_ensure",
    "topology_search", "topology_resolve", "virtuoso_view_capture",
})
_READ_SKILL_CALLS = {
    "let", "prog", "progn", "if", "when", "unless", "foreach", "setof", "setq",
    "list", "cons", "car", "cdr", "cadr", "caddr", "nth", "length", "append", "reverse", "member",
    "ddGetObj", "ddGetObjChildren", "techGetTechFile",
    "cdfGetBaseCellCDF", "cdfGetCellCDF", "cdfGetInstCDF", "cdfGetLibCDF", "cdfGetParamByName",
    "geGetEditCellView", "geGetWindowCellView", "getDirFiles",
    "dbGetOpenCellViews", "dbOpenCellViewByType", "schGetEnv", "lxGetConnRef",
}
_SKILL_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_SKILL_TOKEN = re.compile(r'"(?:\\[\s\S]|[^"\\])*"|;[^\r\n]*|/\*[\s\S]*?\*/|\s+|[A-Za-z_][A-Za-z_0-9]*'
                          r"|[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|~>|->|[=!<>]=|\+\+|--|&&|\|\||[()'+*/:<>=!.,-]|[\s\S]")
_SKILL_PUNCTUATION = re.compile(r"~>|->|[=!<>]=|&&|\|\||[()'+*/:<>=!.,-]")


def _skill_has_single_value(tokens, start):
    """Admit one atom, property chain, or parenthesized expression."""
    i = start
    if _SKILL_NAME.fullmatch(tokens[i]) and tokens[i + 1] == "(":
        i += 1
    if tokens[i] == "(":
        depth = 1
        i += 1
        while i < len(tokens) and depth:
            depth += (tokens[i] == "(") - (tokens[i] == ")")
            i += 1
    elif tokens[i] and (_SKILL_NAME.fullmatch(tokens[i]) or tokens[i][0] in '"0123456789'):
        i += 1
    else:
        return False
    while i + 1 < len(tokens) and tokens[i] in {"~>", "->"} and _SKILL_NAME.fullmatch(tokens[i + 1]):
        i += 2
    return i < len(tokens) and tokens[i] == ")"


def _read_only_skill(tokens):
    # Keep the recognized inspection forms in sync with DSH's early feedback.
    # All other expressions require an explicit raw execution capability.
    if not tokens:
        return False
    scopes = []
    padded = ["", "", *tokens, "", ""]
    for i, token in enumerate(tokens, 2):
        previous = padded[i - 1]
        if token == "(":
            if len(scopes) >= 64:
                return False
            outer = scopes[-1] if scopes else {}
            if outer.get("binder") == i:
                try:
                    end = padded.index(")", i)
                except ValueError:
                    return False
                if not all(_SKILL_NAME.fullmatch(name) for name in padded[i + 1:end]):
                    return False
                outer["locals"] = padded[i + 1:end]
                scopes.append({})
                continue
            prefix = (i - 1 not in {outer.get("lisp_head"), outer.get("setq_target")}
                      and _SKILL_NAME.fullmatch(previous))
            head = padded[i + 1]
            implicit_call = _SKILL_NAME.fullmatch(head) and padded[i + 2] not in {"~>", "->"}
            name = previous if prefix else head if implicit_call else None
            start = i + (1 if prefix else 2)
            if name and name not in _READ_SKILL_CALLS:
                return False
            if name == "schGetEnv" and (padded[start] != '"schSnapSpacing"' or padded[start + 1] != ")"):
                return False
            if name == "lxGetConnRef" and not _skill_has_single_value(padded, start):
                return False
            if name == "setq" and (not any(padded[start] in scope.get("locals", ()) for scope in scopes)
                                   or not _skill_has_single_value(padded, start + 1)):
                return False
            if name in {"dbOpenCellViewByType", "ddGetObj"}:
                try:
                    end = padded.index(")", start)
                except ValueError:
                    return False
                arity = end - start
                if not 1 <= arity <= 6 or not all(
                        arg.startswith('"') or _SKILL_NAME.fullmatch(arg) for arg in padded[start:end]):
                    return False
                if name == "dbOpenCellViewByType" and (arity != 5 or padded[start + 4] != '"r"'):
                    return False
                if name == "ddGetObj" and ((arity >= 5 and padded[start + 4] != "nil")
                                           or (arity == 6 and padded[start + 5] != '"r"')):
                    return False
            scopes.append({"lisp_head": i + 1 if not prefix and name else None,
                           "binder": start if name in {"let", "prog"} else None,
                           "setq_target": start if name == "setq" else None})
        elif token == ")":
            if not scopes:
                return False
            scopes.pop()
        elif token == "=":
            if padded[i - 2] in {"~>", "->"} or not any(previous in scope.get("locals", ()) for scope in scopes):
                return False
        elif not ((token.startswith('"') and len(token) >= 2) or _SKILL_NAME.fullmatch(token)
                  or token[0] in "0123456789" or _SKILL_PUNCTUATION.fullmatch(token)):
            return False
    return not scopes


def raw_skill_read_only(tool, arguments):
    """Return None for structured tools, or a read-only verdict for raw SKILL."""
    if tool not in _RAW_SKILL_FIELDS:
        return None
    return _read_only_skill(_skill_tokens(tool, arguments))


def _skill_tokens(tool, arguments):
    field = "template" if tool == "virtuoso_execute_shortcut" and "template" in arguments else _RAW_SKILL_FIELDS.get(tool)
    source = arguments.get(field)
    if not isinstance(source, str) or len(source) > 100_000:
        return []
    return [token for token in _SKILL_TOKEN.findall(source) if not token.isspace() and not token.startswith((";", "/*"))]


def _raw_skill_denial(tool, arguments, *, arbitrary=False):
    if not arbitrary and tool not in _RAW_SKILL_FIELDS:
        return None
    tokens = _skill_tokens(tool, arguments)
    if _read_only_skill(tokens):
        return None
    if any(token.startswith(("awvCreatePlotWindow", "awvPlotWaveform", "hiCreate")) for token in tokens):
        redirect = "Use virtuoso_waveform_plot to plot saved waveforms."
    elif (any(token.startswith(("schPinListTo", "schCreateSymbol")) for token in tokens)
          or ('"symbol"' in tokens and "dbOpenCellViewByType" in tokens and ('"w"' in tokens or '"a"' in tokens))):
        redirect = "Use virtuoso_symbol_generate to create the symbol from a saved schematic."
    elif any(token.startswith(("lxGenFromSource", "lxRoute", "lxSetConnRef")) for token in tokens) or '"layout"' in tokens:
        redirect = "Use virtuoso_vxl with action gen_from_source, place_pins, or route for layout changes."
    elif any(token.startswith(("dbOpenCellViewByType", "dbCreate", "dbDelete", "dbReplaceProp", "dbSave",
                               "dbMake", "schCreate")) for token in tokens):
        redirect = "Use virtuoso_schematic_draw to build a schematic or virtuoso_schematic_patch to edit it."
    else:
        redirect = "Use virtuoso_query or virtuoso_context_query for readback, and a structured tool for changes."
    return "Raw SKILL requires debug permission for writes, GUI operations, or unrecognized expressions. " + redirect


class ToolPermissionError(PermissionError):
    pass


@dataclass(frozen=True)
class Principal:
    name: str = "local"
    permissions: frozenset[str] = field(default_factory=frozenset)


class ToolPolicy:
    """Restrict raw SKILL to recognized reads by default.

    With enforce_permissions=True, callers must provide Principal capabilities.
    A guard can inspect arguments (for example, constrain a design directory).
    Policy is evaluated before durable job creation and before worker dispatch.
    Explicitly enable raw debugging in the service process with EDA_ALLOW_RAW_WRITE=1.
    """

    def __init__(self, allowed_names=("*",), denied_names=(), allowed_mutabilities=None,
                 enforce_permissions=False, guard: Callable | None = None, allow_raw_write=None):
        self.allowed_names = tuple(allowed_names)
        self.denied_names = tuple(denied_names)
        self.allowed_mutabilities = frozenset(("read", "run", "write", "control") if allowed_mutabilities is None else allowed_mutabilities)
        self.enforce_permissions = enforce_permissions
        self.guard = guard
        self.allow_raw_write = (os.environ.get("EDA_ALLOW_RAW_WRITE") == "1" if allow_raw_write is None
                                else allow_raw_write is True)

    def permits(self, tool, principal=None):
        principal = principal or Principal()
        return (any(fnmatchcase(tool.name, mask) for mask in self.allowed_names)
                and not any(fnmatchcase(tool.name, mask) for mask in self.denied_names)
                and tool.mutability in self.allowed_mutabilities
                and (not self.enforce_permissions or set(tool.permissions) <= set(principal.permissions)))

    def authorize(self, tool, arguments, principal=None):
        principal = principal or Principal()
        if tool.name == "virtuoso_session_ensure" and "lib" in arguments:
            tool = replace(tool, mutability="write")
        if not self.permits(tool, principal) or (self.guard and not self.guard(tool, arguments, principal)):
            raise ToolPermissionError(f"Tool access denied: {tool.name}")
        if not self.allow_raw_write:
            arbitrary = tool.schema().get("_meta", {}).get("edastack", {}).get("skill_execution") == "arbitrary"
            if reason := _raw_skill_denial(tool.name, arguments, arbitrary=arbitrary):
                # The HTTP and MCP entry points surface argument errors to callers.
                raise ValueError(reason)

    def describe(self):
        return {"allowed_names": list(self.allowed_names), "denied_names": list(self.denied_names),
                "allowed_mutabilities": sorted(self.allowed_mutabilities),
                "enforce_permissions": self.enforce_permissions, "argument_guard": self.guard is not None,
                "allow_raw_write": self.allow_raw_write}
