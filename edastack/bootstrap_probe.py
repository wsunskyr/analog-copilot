"""Read-only filesystem discovery and local, unactivated EDA configuration drafts."""
from __future__ import annotations

import inspect
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from .skill_capabilities import build_capability_probe_skill, parse_capability_probe, render_startup_card


def _design_dm_probe_fallback(workspaces=(), *, env=None, tool_paths=None):
    """Stdlib-only DesignDM probe used by zero-install remote host probes."""
    import os
    import re
    import shutil
    from pathlib import Path

    environment = os.environ if env is None else env
    path_env = environment.get("PATH", "")

    def _resolve_exec(names, env_homes=()):
        candidates = []
        if tool_paths:
            for key in names:
                if tool_paths.get(key):
                    candidates.append(str(tool_paths[key]))
        for name in names:
            found = shutil.which(name, path=path_env)
            if found:
                candidates.append(found)
        for var in env_homes:
            base = environment.get(var, "").strip()
            if base:
                for name in names:
                    candidates.append(str(Path(base).expanduser() / "bin" / name))
        seen = []
        for raw in candidates:
            candidate = Path(raw).expanduser()
            text = str(candidate)
            if text not in seen:
                seen.append(text)
            try:
                if not candidate.is_absolute() and "/" not in text:
                    resolved = shutil.which(text, path=path_env)
                    if resolved:
                        return str(Path(resolved).resolve()), seen
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate.resolve()), seen
            except OSError:
                continue
        return None, seen

    roots = []
    for raw in workspaces or ():
        try:
            path = Path(raw).expanduser()
            if not path.is_absolute():
                continue
            roots.append(path.resolve())
        except (OSError, TypeError, ValueError):
            continue
    if not roots:
        try:
            roots.append(Path.cwd().resolve())
        except OSError:
            pass
    root = roots[0] if roots else Path.cwd().resolve()
    ordered = []
    for base in roots:
        for candidate in (base, *base.parents):
            if candidate not in ordered:
                ordered.append(candidate)

    sos_workarea = next((path for path in ordered if (path / ".SOS").is_dir()), None)
    soscmd_exe, soscmd_candidates = _resolve_exec(("soscmd",), env_homes=("SOS_HOME", "CLIOSOFT_DIR"))
    hooks = []
    for path in ordered:
        init = path / ".cdsinit"
        try:
            if not init.is_file() or init.is_symlink():
                continue
            text = init.read_text(encoding="utf-8", errors="replace")[:256 * 1024]
        except OSError:
            continue
        if "cds_sosviadfII.il" in text or re.search(r"\bsosInit\b", text):
            hooks.append(str(init))
    hooks = sorted(set(hooks))
    sos_detected = sos_workarea is not None and soscmd_exe is not None

    oagit_exe, oagit_candidates = _resolve_exec(("oagit", "oa_git"), env_homes=("OAGIT_HOME", "OA_GIT_HOME"))
    oagit_marker = None
    for path in ordered:
        for marker_name in (".oagit", ".oa_git"):
            candidate = path / marker_name
            try:
                if candidate.exists():
                    oagit_marker = candidate
                    break
            except OSError:
                continue
        if oagit_marker is not None:
            break
    oagit_detected = bool(oagit_exe is not None or oagit_marker is not None)

    git_root = None
    for path in ordered:
        marker = path / ".git"
        try:
            if marker.is_file() or (marker.is_dir() and (marker / "HEAD").is_file()):
                git_root = path
                break
        except OSError:
            continue
    git_exe, _ = _resolve_exec(("git",))
    git_detected = git_root is not None

    available = [name for name, ok in (("cliosoft_sos", sos_detected), ("oagit", oagit_detected),
                                       ("external_git", git_detected)) if ok]
    selected = available[0] if available else "none"
    guidance = {
        "cliosoft_sos": "Cliosoft SOS workarea detected. Use external soscmd status/checkout/checkin directly without modifying .SOS.",
        "oagit": "External OA_git (oagit) detected. Manage OA design revisions directly with your external oagit workflow.",
        "external_git": "External Git repository detected. Manage design revisions directly with Git or configure external oagit / Cliosoft SOS.",
        "none": "No external design DM detected. Configure external OA_git (oagit) or Cliosoft SOS (SOS_HOME/CLIOSOFT_DIR with bin/soscmd and a .SOS workarea) if needed.",
    }[selected]
    return {
        "schema_version": 1,
        "backend": selected,
        "selected_backend": selected,
        "available_backends": available,
        "sos_detected": sos_detected,
        "soscmd": soscmd_exe,
        "soscmd_candidates": soscmd_candidates,
        "sos_home": environment.get("SOS_HOME"),
        "cliosoft_dir": environment.get("CLIOSOFT_DIR"),
        "sos_workarea": str(sos_workarea) if sos_workarea else None,
        "cdsinit_hooks": hooks,
        "cdsinit_sos_hook": bool(hooks),
        "oagit_detected": oagit_detected,
        "oagit_executable": oagit_exe,
        "oagit_marker": str(oagit_marker) if oagit_marker else None,
        "git_detected": git_detected,
        "git_root": str(git_root) if git_root else None,
        "sos": {
            "detected": sos_detected,
            "executable": soscmd_exe,
            "candidates": soscmd_candidates,
            "workarea": str(sos_workarea) if sos_workarea else None,
            "sos_home": environment.get("SOS_HOME"),
            "cliosoft_dir": environment.get("CLIOSOFT_DIR"),
            "cdsinit_hooks": hooks,
            "cdsinit_sos_hook": bool(hooks),
        },
        "oagit": {
            "detected": oagit_detected,
            "executable": oagit_exe,
            "candidates": oagit_candidates,
            "marker": str(oagit_marker) if oagit_marker else None,
            "workarea": str(oagit_marker.parent) if oagit_marker else None,
        },
        "git": {
            "detected": git_detected,
            "executable": git_exe,
            "repo_root": str(git_root) if git_root else None,
        },
        "workspace": str(root),
        "guidance": guidance,
    }


def design_dm_probe(workspaces=(), *, env=None, tool_paths=None):
    """Use DesignDM's canonical probe locally and a stdlib fallback remotely."""
    try:
        from .design_vcs import detect_design_dm
    except (ImportError, ModuleNotFoundError):
        return _design_dm_probe_fallback(workspaces, env=env, tool_paths=tool_paths)
    ws_list = tuple(workspaces) if workspaces else ()
    workspace = ws_list[0] if ws_list else None
    extra = ws_list[1:] if len(ws_list) > 1 else ()
    try:
        return detect_design_dm(workspace, env=env, tool_paths=tool_paths, extra_workspaces=extra)
    except (ImportError, ModuleNotFoundError):
        return _design_dm_probe_fallback(workspaces, env=env, tool_paths=tool_paths)


# Alias used by a few host integrations that call all discovery helpers with
# a ``probe_*`` prefix.
probe_design_dm = design_dm_probe


def _host_inventory(roots, pdk_roots, max_depth, include_cwd, tool_paths=None, inspect_path=True):
    # This function runs unchanged on the workstation and over SSH with stdlib only.
    import os
    import re
    import shlex
    import stat
    import subprocess
    from collections import deque
    from itertools import islice
    from pathlib import Path

    tools = ("virtuoso", "spectre", "calibre", "spfchecker", "Xvfb", "dbus-run-session", "bsub")
    protected = re.compile(
        r"(?i)^(?:\.(?:cadence|config|ssh|gnupg|env|git|runtime|venv|cache)(?:[._-].*)?|"
        r"lic(?:ense)?s?(?:[._-].*)?|secrets?(?:[._-].*)?|"
        r"credentials?(?:[._-].*)?|tokens?(?:[._-].*)?|keys?|tls|virastack\w*|"
        r"jedai\w*|chipstack_artifacts|_internal|prism|innostack|installscape\w*|patch|"
        r".*[._-](?:license|secret|credential|token)[._-].*|config\.backup-.*|"
        r".*\.(?:enc|vault|vlt|kb|lic|key|pem|sdp|p12|pfx))$"
    )
    enclosure = re.compile(rb"(?i)^\s*(?:<encrypted_body\b|\.protect\b|(?:`pragma\s+)?protect\b|"
                           rb"(?:#|//)?\s*(?:begin[_ ]protected|encrypted[_ ]body)\b|v\d+\.\d+::)")
    tech_files = {"tech.db", "techfile.cds", "techfile.tf", "oatech.db"}
    pv_tokens = {"drc": "drc", "lvs": "lvs", "pex": "pex", "xrc": "pex", "rcx": "pex"}
    issues = set()
    found_tools = {name: {} for name in tools}
    cds_libs, techlibs, maps, models, decks = {}, set(), {}, {}, {}
    text_budget = 16 * 1024 * 1024

    def permitted(path):
        return path.is_absolute() and all(
            not protected.fullmatch(part) and all(ord(c) >= 32 and ord(c) != 127 and c not in '"\\' for c in part)
            for part in path.parts[1:]
        )

    def text_lines(path):
        # Walk directory descriptors to avoid reading through replaced symlinks.
        # A hardlink can disguise a protected file under an otherwise allowed name.
        nonlocal text_budget
        if text_budget <= 0:
            issues.add(("", "text_budget_limit"))
            return
        try:
            dir_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
            try:
                for part in path.parts[1:-1]:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
                    os.close(dir_fd)
                    dir_fd = child
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            finally:
                os.close(dir_fd)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    issues.add((str(path), "non_regular_or_linked_input"))
                    return
                remaining = min(text_budget, 128 * 1024)
                while remaining > 0:
                    line = stream.readline(min(remaining + 1, 8193))
                    if not line:
                        return
                    text_budget -= len(line)
                    if b"\0" in line or enclosure.match(line):
                        issues.add((str(path), "protected_or_binary_content"))
                        return
                    if len(line) > min(remaining, 8192):
                        break
                    remaining -= len(line)
                    yield line.decode("utf-8", errors="replace")
                issues.add((str(path), "text_scan_limit"))
        except OSError:
            issues.add((str(path), "unreadable_input"))

    def tool_candidate(path, name=None):
        try:
            if not permitted(path):
                return
            target = path.resolve(strict=True)
            if (permitted(target) and target.is_file() and os.access(target, os.X_OK)):
                found_tools.setdefault(name or path.name, {})[str(path)] = str(target)
        except (OSError, RuntimeError):
            issues.add((str(path), "unreadable_executable"))

    def inspect_file(path):
        name = path.name.lower()
        if path.name in tools:
            tool_candidate(path)
        elif name == "cds.lib":
            definitions = {}
            for line in text_lines(path):
                if not re.match(r"(?i)^\s*define\s", line):
                    continue
                try:
                    _, lib, location = shlex.split(line, comments=True)
                except ValueError:
                    continue
                if "$" not in location and not location.startswith("~") and re.fullmatch(r"[\w.-]+", lib):
                    location = Path(os.path.normpath(path.parent / location))
                    if permitted(location):
                        definitions[lib] = str(location)
            cds_libs[str(path)] = definitions
        elif name in tech_files:
            techlibs.add(str(path.parent))
        elif name.endswith(".layermap"):
            layers = {"pin_layers": {}, "routing_layers": {}}
            for line in text_lines(path):
                match = re.match(r"^\s*(\w+)\s+(\w+)\s+(\d{1,6})\s+(\d{1,6})(?:\s|$)", line)
                if match:
                    layer, purpose, number, datatype = match.groups()
                    if purpose.lower() == "pin":
                        layers["pin_layers"][f"{layer}/{purpose}"] = [int(number), int(datatype)]
                    elif purpose.lower() == "drawing" and re.fullmatch(r"(?i)(?:metal|me|m)\d+|ap|al_rdl", layer):
                        layers["routing_layers"][f"{layer}/{purpose}"] = [int(number), int(datatype)]
            maps[str(path)] = layers
        elif name.endswith(".scs"):
            sections = set()
            for line in text_lines(path):
                match = re.match(r"(?i)^\s*section\s+([a-z][a-z0-9_]{0,63})(?:\s|$)", line)
                if match:
                    sections.add(match[1])
            models[str(path)] = sorted(sections)
        else:
            # Decks are identified by their path, never opened, parsed or copied.
            tokens = re.split(r"[^a-z0-9]+", name)
            parent_tokens = [part.lower() for part in reversed(path.parent.parts)]
            mode = next((pv_tokens[token] for token in parent_tokens if token in pv_tokens), None)
            mode = mode or next((pv_tokens[token] for token in tokens if token in pv_tokens), None)
            calibre_format = path.suffix.lower() in {".svrf", ".tvf", ".rule", ".deck"}
            if mode and (path.suffix.lower().lstrip(".") in pv_tokens or "calibre" in parent_tokens
                         and (calibre_format or name in {"deck", "rules", "runset"} or "calibre" in tokens)):
                decks[str(path)] = mode

    for name, path in (tool_paths or {}).items():
        tool_candidate(Path(path), name)
    for entry in os.get_exec_path() if inspect_path else ():
        if Path(entry).is_absolute():
            for name in tools:
                candidate = Path(entry) / name
                if permitted(candidate) and candidate.is_file():
                    tool_candidate(candidate)

    if include_cwd:
        candidate = Path.cwd() / "cds.lib"
        if permitted(candidate) and candidate.is_file() and not candidate.is_symlink():
            inspect_file(candidate)
    queue = deque((Path(path), 0) for path in dict.fromkeys(pdk_roots + roots))
    scanned, budget = set(), 30_000
    while queue and budget > 0:
        directory, depth = queue.popleft()
        try:
            if (directory in scanned or not permitted(directory)
                    or directory.resolve(strict=True) != directory or not directory.is_dir()):
                if directory not in scanned:
                    issues.add((str(directory), "skipped_scan_root"))
                continue
            scanned.add(directory)
            with os.scandir(directory) as entries:
                batch = list(islice(entries, budget + 1))
            if len(batch) > budget:
                budget = 0
                break
            budget -= len(batch)
            for item in sorted(batch, key=lambda entry: entry.name):
                path = directory / item.name
                if item.name.startswith(".") or not permitted(path):
                    continue
                if item.is_dir(follow_symlinks=False):
                    if depth < max_depth:
                        queue.append((path, depth + 1))
                    else:
                        issues.add((str(directory), "depth_limit"))
                elif item.is_file(follow_symlinks=False) or item.is_symlink() and path.name in tools:
                    inspect_file(path)
        except (OSError, RuntimeError):
            issues.add((str(directory), "unreadable_scan_directory"))
    if budget <= 0:
        issues.add(("", "entry_scan_limit"))

    def version_metadata(name, target):
        # Package databases and directory labels require no execution of vendor binaries.
        parts = Path(target).parts[1:]
        if parts[:1] == ("usr",) and parts[:2] != ("usr", "local"):
            for package_query in (["/usr/bin/dpkg-query", "-S", target],
                                  ["/usr/bin/rpm", "-qf", "--qf", "%{VERSION}-%{RELEASE}", target]):
                try:
                    result = subprocess.run(package_query, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            universal_newlines=True, timeout=2,
                                            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
                    if result.returncode != 0:
                        continue
                    version = result.stdout.strip()
                    if package_query[0].endswith("dpkg-query"):
                        package = version.split(": ", 1)[0]
                        if not re.fullmatch(r"[a-z0-9+.:\-]+", package):
                            continue
                        result = subprocess.run([package_query[0], "-W", "-f=${Version}", package], stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE, universal_newlines=True, timeout=2,
                                                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
                        version = result.stdout.strip() if result.returncode == 0 else ""
                    if re.fullmatch(r"\d[\w.+:~\-]{0,95}", version, re.ASCII):
                        return version, "package_metadata"
                except (OSError, subprocess.TimeoutExpired):
                    continue
        aliases = {"virtuoso": "virtuoso|icadvm|ic", "calibre": "calibre|aok_cal|cal", "bsub": "bsub|lsf"}
        tag = aliases.get(name, re.escape(name))
        for part in reversed(Path(target).parts[:-1]):
            match = re.fullmatch(rf"(?i)(?:{tag})[-_]?v?(\d[\d._-]*\d|\d)", part)
            if match:
                return match[1], "install_path"
        return None, "unresolved"

    inventory = {}
    for name, candidates in found_tools.items():
        inventory[name] = []
        versions = {}
        for path, target in islice(candidates.items(), 12):
            if target not in versions:
                versions[target] = version_metadata(name, target)
            version, source = versions[target]
            inventory[name].append({"path": path, "resolved_path": target, "version": version, "version_source": source})
    return {"home": str(Path.home()), "tools": inventory, "cds_libs": cds_libs, "oa_techlibs": sorted(techlibs),
            "layermaps": maps, "spectre_models": models, "calibre_decks": decks,
            "design_dm": design_dm_probe(roots + pdk_roots, tool_paths=tool_paths),
            "limitations": [{"path": path, "reason": reason} for path, reason in sorted(issues)]}


def _roots(paths):
    result = []
    for raw in paths:
        value = str(raw)
        path = PurePosixPath(value)
        if (not path.is_absolute() or len(path.parts) < 2 or value != str(path) or ".." in path.parts
                or value.startswith("//") or any(ord(c) < 32 for c in value)):
            raise ValueError("scan roots must be normalized, dedicated absolute POSIX directories")
        result.append(value)
    return list(dict.fromkeys(result))


class ProbeUnavailable(RuntimeError):
    pass


def run_host_probe(probe, arguments, *, ssh_alias=None, timeout=90, runner=None, ssh_python="/usr/bin/python3"):
    """Run fixed, stdlib-only probe code and return its bounded metadata response."""
    command = [sys.executable, "-I", "-S", "-B", "-"]
    if ssh_alias is not None:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", ssh_alias):
            raise ValueError("ssh-alias must be a configured SSH host alias")
        command = ["/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o",
                   "StrictHostKeyChecking=yes", ssh_alias, f"{ssh_python} -I -S -B -"]
    payload = json.dumps(arguments, allow_nan=False)
    source = inspect.getsource(probe)
    if probe is _host_inventory:
        source += "\n" + inspect.getsource(design_dm_probe)
        source += "\n" + inspect.getsource(_design_dm_probe_fallback)
    elif probe is design_dm_probe:
        source += "\n" + inspect.getsource(_design_dm_probe_fallback)
    script = f"import json\n{source}\nprint(json.dumps({probe.__name__}(*json.loads({payload!r}))))\n"
    try:
        result = (runner or subprocess.run)(command, input=script, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProbeUnavailable("Host probe could not complete") from exc
    if result.returncode != 0:
        raise ProbeUnavailable(f"{'SSH metadata' if ssh_alias else 'Local'} probe failed (exit {result.returncode})")
    try:
        if len(result.stdout) > 32 * 1024 * 1024:
            raise ValueError("Unexpected metadata size")
        value = json.loads(result.stdout)
    except ValueError as exc:
        raise ProbeUnavailable("Host probe returned invalid metadata JSON") from exc
    if not isinstance(value, dict):
        raise ProbeUnavailable("Host probe returned unexpected metadata")
    return value


def _drafts(inventory, scan_roots, explicit_roots):
    from .pdk_registry import PV_MODES, _validate_config

    def nearest_root(path, roots):
        return next((parent for parent in (path, *path.parents) if parent in roots), None)

    def select(paths, preferred=()):
        if len(paths) == 1:
            return paths[0]
        choices = [path for path in paths if PurePosixPath(path).name.lower() in preferred]
        return choices[0] if len(choices) == 1 else None

    explicit = set(map(PurePosixPath, explicit_roots))
    boundaries = explicit | set(map(PurePosixPath, scan_roots))
    candidates = set(explicit)
    for key, primary, secondary in (("spectre_models", {"models", "model"}, {"spectre"}),
                                    ("calibre_decks", {"calibre"}, {"drc", "lvs", "xrc", "rcx", "pex"})):
        for name in inventory[key]:
            path = PurePosixPath(name)
            if nearest_root(path, explicit) is not None:
                continue
            boundary = nearest_root(path, boundaries)
            if boundary is None:
                continue
            parents = [parent for parent in path.parents if parent != boundary and parent.is_relative_to(boundary)]
            primary_root = next((parent.parent for parent in parents if parent.name.lower() in primary), None)
            secondary_root = next((parent.parent for parent in parents if parent.name.lower() in secondary), path.parent)
            candidates.add(primary_root or secondary_root)
    for path in map(PurePosixPath, inventory["oa_techlibs"]):
        if nearest_root(path, candidates) is None:
            boundary = nearest_root(path, boundaries)
            candidates.add(path if path == boundary else path.parent)
    for name in inventory["layermaps"]:
        path = PurePosixPath(name)
        if nearest_root(path, candidates) is None:
            candidates.add(path.parent)

    kinds = ("oa_techlibs", "layermaps", "spectre_models", "calibre_decks")
    grouped = {root: {key: [] for key in kinds} for root in candidates}
    for key in kinds:
        for path in sorted(inventory[key]):
            root = nearest_root(PurePosixPath(path), candidates)
            if root is not None:
                grouped[root][key].append(path)

    used = set()
    for root in sorted(candidates):
        evidence = grouped[root]
        if not any(evidence.values()):
            continue
        base = re.sub(r"[^a-z0-9_-]+", "-", root.name.lower()).strip("-_")
        base = base if re.match(r"^[a-z]", base) else f"pdk-{base or 'site'}"
        pdk_id = base
        for index in range(2, len(used) + 2):
            if pdk_id not in used:
                break
            pdk_id = f"{base}-{index}"
        used.add(pdk_id)

        unresolved = ["default_metal_stack", "supported_stacks", "spectre.default_section", "cdf", "pv.availability"]
        tech = select(evidence["oa_techlibs"])
        tech_names = sorted({lib for defs in inventory["cds_libs"].values() for lib, path in defs.items() if path == tech})
        tech_name = tech_names[0] if len(tech_names) == 1 else PurePosixPath(tech).name if tech else None
        if not tech_name or len(tech_names) != 1:
            unresolved.append("oa_tech_lib")
        layermap = select(evidence["layermaps"])
        layers = inventory["layermaps"].get(layermap, {})
        model = select(evidence["spectre_models"], ("top.scs", "models.scs"))
        sections = inventory["spectre_models"].get(model, [])
        section = next((name for name in sections if name.lower() in {"tt", "tt_lib", "typ", "typical", "nominal"}),
                       sections[0] if sections else None)
        stacks = {}
        for path in evidence["calibre_decks"] + evidence["layermaps"]:
            for stack in re.findall(r"(?i)(?<![a-z0-9])\d+p\d+m(?:_\d+x\d+z\d+u)?(?![a-z0-9])",
                                    str(PurePosixPath(path).relative_to(root))):
                stacks.setdefault(stack.lower(), stack)
        supported = sorted(stacks.values()) or ["UNRESOLVED"]
        pv = {"availability": {stack: dict.fromkeys(PV_MODES, "unavailable") for stack in supported}}
        for mode in PV_MODES:
            paths = [path for path in evidence["calibre_decks"] if inventory["calibre_decks"][path] == mode]
            preferred = ("calibre.pex", "calibre.xrc", "calibre.rcx") if mode == "pex" else (f"calibre.{mode}",)
            deck = select(paths, preferred)
            pv[mode] = {"deck": deck, "aux_dir": str(PurePosixPath(deck).parent) if deck else None,
                        "aux_files": [], "extra_aux": [], "tvf": False, "block_mode_undefines": [],
                        "block_mode_defines": [], "virtual_connect_colon": None}
            unresolved.append(f"pv.{mode}")
        spec = {"pdk_id": pdk_id, "oa_tech_lib": tech_name, "layermap": layermap,
                "pin_layers": layers.get("pin_layers", {}), "routing_layers": layers.get("routing_layers", {}),
                "default_metal_stack": supported[0], "supported_stacks": supported,
                "spectre": {"model_file": model, "default_section": section, "sections": sections, "rc_corners": {}},
                "pv": pv, "dspf": None, "cdf": {"grid_unit": "um", "mos": None, "rf_mos": None}}
        for name in ("layermap", "pin_layers", "routing_layers"):
            if not spec[name] or len(evidence["layermaps"]) > 1:
                unresolved.append(name)
        if not model or len(evidence["spectre_models"]) > 1:
            unresolved.append("spectre.model_file")
        error = None
        try:
            _validate_config(spec)
        except ValueError as exc:
            error = str(exc)
        path = f"{'pdk' if error is None else 'incomplete-pdk'}/{pdk_id}.json"
        yield path, spec, {"pdk_id": pdk_id, "root": str(root), "draft": path, "registry_compatible": error is None,
                           "validation_error": error, "unresolved_fields": sorted(set(unresolved)), "evidence": evidence}


def capability_profile(evaluate_virtuoso=None, *, root=None, calibre_ready=False):
    """Inspect the selected CIW through a caller-owned read-only evaluator, when supplied."""
    matrix, endpoint, status = None, None, "unprobed"
    if evaluate_virtuoso is not None:
        skill = build_capability_probe_skill(root=root)
        try:
            reply = evaluate_virtuoso(skill)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            status = "unavailable"
        else:
            if isinstance(reply, dict) and set(reply) == {"output", "endpoint"}:
                endpoint, reply = reply["endpoint"], reply["output"]
            matrix = parse_capability_probe(reply, root=root, calibre_ready=calibre_ready)
    card = render_startup_card(matrix, root=root)
    if matrix is None:
        matrix = {**parse_capability_probe(None, root=root, calibre_ready=calibre_ready, attached=False),
                  "probe_status": status}
    if endpoint is not None:
        matrix["virtuoso_endpoint"] = endpoint
    maestro = matrix["capabilities"]["simulation_maestro"]
    if maestro["status"] == "native_full":
        maestro.update(native_full_scope="nominal_corner", named_corner_bindings="unprobed")
        maestro["instructions"] += " This probe covers nominal-corner bindings. Named corners and model sections require separate evidence."
        card += "\nMaestro 符号探测覆盖标称角。命名工艺角与模型区段绑定尚未探测。\n"
    return {**matrix, "startup_card": card}


def _attached_probe_main():
    from .virtuoso_adapter import _existing_client, _load_environment, classify_bridge

    root = os.environ.get("EDASTACK_ROOT")
    skill = build_capability_probe_skill(root=Path(root) if root else None)
    if sys.stdin.read(len(skill) + 1) != skill:
        raise ValueError("Expected the fixed Virtuoso capability query")
    profile = sys.argv[1] or None
    expected = sys.argv[2] if len(sys.argv) > 2 else None
    if expected:
        from virtuoso_bridge.transport.tunnel import SSHClient

        profile = _load_environment(profile)
        state = SSHClient.read_state(profile)
        if not state or state.get("target") != expected:
            raise ValueError("Saved bridge endpoint differs from the registered daemon target")
    client, endpoint = _existing_client(profile, 6)
    try:
        if expected and endpoint.get("target") != expected:
            raise ValueError("Attached bridge endpoint differs from the registered daemon target")
        result = client.execute_skill(skill, timeout=6, retry_connect=False).model_dump(mode="json")
    finally:
        client.close()
    if classify_bridge(result) != "succeeded":
        raise RuntimeError("Virtuoso symbol query did not complete")
    provenance = {key: endpoint.get(key) for key in ("profile", "target", "mode", "local_port")}
    if selected := endpoint.get("selected_instance"):
        provenance["selected_instance"] = {key: selected[key] for key in ("pid", "instance", "port") if key in selected}
    print(json.dumps({"output": result.get("output"), "endpoint": provenance}))


def query_attached_virtuoso(ctx, skill, *, profile=None, expected_target=None):
    """Use the existing attached bridge in an isolated process with the CIW lock held."""
    from .managed_bootstrap import worker_environment
    from .virtuoso_adapter import NotConfigured, _gui_lock, _managed_profile

    settings = ctx.settings
    profile, managed = _managed_profile(ctx, profile)
    python = (
        settings.resolved_bridge_python()
        if hasattr(settings, "resolved_bridge_python")
        else Path(getattr(settings, "bridge_python", None) or sys.executable)
    )
    source = (
        settings.resolved_bridge_src()
        if hasattr(settings, "resolved_bridge_src")
        else (Path(settings.bridge_src) if getattr(settings, "bridge_src", None) else None)
    )
    if managed is not None or source is None or not (python.is_file() and source.is_dir()):
        raise NotConfigured("No attached Virtuoso runtime is configured for this probe")
    cwd = getattr(settings, "bridge_root", None) or source.parent
    env = dict(worker_environment(settings), EDASTACK_ROOT=str(settings.root),
               PYTHONPATH=os.pathsep.join((str(Path(__file__).resolve().parents[1]), str(source))))
    with _gui_lock(settings.data_dir / "virtuoso.gui.lock", 1, ctx.cancelled):
        if (settings.data_dir / "virtuoso.pending.json").exists():
            raise NotConfigured("An earlier Virtuoso request requires reconciliation")
        result = subprocess.run([str(python), "-B", "-c",
                                 "from edastack.bootstrap_probe import _attached_probe_main; _attached_probe_main()",
                                 profile or "", expected_target or ""], input=skill, cwd=cwd, env=env,
                                capture_output=True, text=True, timeout=15, check=True)
    return json.loads(result.stdout)


def bootstrap(out_dir, *, scan_roots=(), pdk_roots=(), ssh_alias=None, remote_root=None, max_depth=8,
              runner=subprocess.run, evaluate_virtuoso=None):
    """Inspect host metadata and write a draft bundle to a new or empty local directory."""
    from .execution_backend import remote_root as validate_remote_root
    from .settings import Settings, configured_readonly_prefixes

    ro_prefixes = list(configured_readonly_prefixes())
    roots, pdk_roots = _roots(scan_roots), _roots(pdk_roots)
    if not 1 <= max_depth <= 12:
        raise ValueError("max-depth must be between 1 and 12")
    include_cwd = not (roots or pdk_roots)
    if include_cwd:
        roots = list(dict.fromkeys([*ro_prefixes, "/opt/pdk", "/opt", "/usr/local", "/pdk", "/pdks", "/tools"]))
    out = Path(out_dir).absolute()
    if out.is_symlink() or out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("bootstrap output must be a new or empty local directory")
    out = out.resolve()
    protected_output_roots = ro_prefixes if ssh_alias is not None else roots + pdk_roots + ro_prefixes
    if any(out.is_relative_to(root) for root in protected_output_roots):
        raise ValueError("bootstrap output must be outside the installation and scanned roots")
    if ssh_alias is None:
        inventory = _host_inventory(roots, pdk_roots, max_depth, include_cwd)
    else:
        try:
            inventory = run_host_probe(_host_inventory, (roots, pdk_roots, max_depth, include_cwd),
                                       ssh_alias=ssh_alias, runner=runner, ssh_python="python3")
        except ProbeUnavailable as exc:
            raise ValueError(str(exc)) from exc
        if not isinstance(inventory.get("home"), str):
            raise ValueError("SSH probe returned unexpected inventory metadata")
    home = inventory.pop("home")
    draft_root = validate_remote_root(remote_root or f"{home}/.local/state/eda-agentstack")
    _roots([draft_root])
    if any(PurePosixPath(draft_root).is_relative_to(root) for root in [*pdk_roots, *ro_prefixes]):
        raise ValueError("remote-root must be outside tool installation and PDK roots")
    settings = {"ssh_alias": ssh_alias or "localhost", "remote_root": draft_root, "execution_backend": "local_ssh",
                "virtuoso_bridge_mcp": False, "embedding_allow_download": False, "reranker_allow_download": False,
                "bridge_root": None, "upstream_key_file": "~/.config/analog-copilot/upstream.env"}
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".bootstrap-", dir=out.parent) as tmp:
        tmp = Path(tmp)
        Settings(data_dir=tmp, api_token=str(os.getpid()), **settings)
        bundle = tmp / "bundle"
        bundle.mkdir(mode=0o700)
        pdks, prompts = [], []
        for path, spec, pdk in _drafts(inventory, roots, pdk_roots):
            pdks.append(pdk)
            prompts.append({"pdk_id": pdk["pdk_id"], "unresolved_fields": pdk["unresolved_fields"]})
            dest = bundle / path
            dest.parent.mkdir(exist_ok=True)
            dest.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
        resource_root = os.environ.get("EDASTACK_ROOT")
        capabilities = capability_profile(evaluate_virtuoso, root=Path(resource_root) if resource_root else None)
        report = {"schema_version": 1, "host": ssh_alias or "local", "scan_roots": roots + pdk_roots,
                  **inventory, **capabilities, "pdks": pdks, "initialization_prompt": {
                      "steps": ["Confirm the target SSH alias and dedicated writable job root.",
                                "Confirm executable versions, license access and any runtime profiles separately.",
                                "Confirm the cds.lib and PDK candidates, then fill each unresolved field.",
                                "Review the defaults and move only confirmed PDK declarations into the active registry."],
                      "settings_to_confirm": ["ssh_alias", "remote_root", "upstream_key_file"],
                      "pdks": prompts}}
        for filename, content in {"config.bootstrap.json": settings, "bootstrap-report.json": report}.items():
            (bundle / filename).write_text(json.dumps(content, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        bundle.rename(out)
    return report


def _host_fingerprint(roots, requests, oa, pdk_roots=(), project_cds_lib=None):
    """Hash the selected closure on its host. No model, OA or deck bytes leave it."""
    from collections import deque
    import hashlib
    import json
    import os
    from pathlib import Path, PurePosixPath
    import re
    import shlex
    import stat

    queue = deque(requests)
    visited, inputs, aliases, symlinks, stamps, evidence = set(), {}, {}, {}, {}, None
    phases, project_declarations = {}, set()
    count, bytes_read = 0, 0
    protected = re.compile(r"(?i)^(?:\.(?:ssh|gnupg|config|git|env)(?:\..*)?|"
                           r"(?:license|credentials?|tokens?|secrets?|keys)(?:[._-].*)?|"
                           r".*\.(?:key|pem|lic|env|p12|pfx))$")
    directives = re.compile(r"(?i)^(include|ahdl_include|\.include|\.inc|\.lib|`include)\s+(.+)$")
    section_start = re.compile(r"(?i)^section\s+(\w+)\s*$")
    section_end = re.compile(r"(?i)^endsection(?:\s+(\w+))?\s*$")
    spice_library = re.compile(r"(?i)^\.lib\s+([A-Za-z_]\w*)\s*$")
    spice_library_end = re.compile(r"(?i)^\.endl(?:\s+(\w+))?\s*$")
    comments = re.compile(r'''"[^"\r\n]*"|'[^'\r\n]*'|/\*|\*/|//''')

    def resolve(raw, extra_root=None):
        path = Path(raw)
        if (not path.is_absolute() or ".." in path.parts
                or any(protected.fullmatch(part) for part in path.parts[1:])):
            raise ValueError(f"Unsupported input path {path}")
        target = path.resolve(strict=True)
        if (not (any(target.is_relative_to(root) for root in allowed)
                 or extra_root is not None and target.is_relative_to(extra_root))
                or any(protected.fullmatch(part) for part in target.parts[1:])
                or any(ord(c) < 32 or ord(c) == 127 or c in '"\\' for c in str(target))):
            raise ValueError(f"Input resolves outside the approved roots or to a protected path: {path}")
        return target

    def signature(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def remember(path, info):
        current = signature(info)
        if stamps.setdefault(str(path), current) != current:
            raise ValueError(f"Input changed during inspection: {path}")

    def open_file(target):
        # The checked path must still be reachable through the same canonical directories.
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in target.parts[1:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            return os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        finally:
            os.close(fd)

    def include(path, name):
        if not name or any(char in name for char in '$~*?{}"\\\0\r\n'):
            raise ValueError(f"Unsupported indirect include in {path}")
        return os.path.normpath(path.parent / name)

    def model_dependencies(stream, digest, path, section):
        current, matches, block_comment = None, 0, False
        while raw := stream.readline(1024 * 1024 + 1):
            if len(raw) > 1024 * 1024:
                raise ValueError(f"Model line exceeds the inspection limit: {path}")
            digest.update(raw)
            line = raw.decode("utf-8-sig", errors="replace")
            if block_comment:
                _, end, line = line.partition("*/")
                if not end:
                    continue
                block_comment = False
            parts, position = [], 0
            for match in comments.finditer(line):
                token = match[0]
                if token == "*/" and block_comment:
                    position, block_comment = match.end(), False
                elif token in ("/*", "//") and not block_comment:
                    parts.append(line[position:match.start()])
                    if token == "//":
                        position = len(line)
                        break
                    block_comment = True
            if not block_comment:
                parts.append(line[position:])
            line = " ".join(parts).strip()
            match = section_start.fullmatch(line) or spice_library.fullmatch(line)
            if match:
                if current is not None:
                    raise ValueError(f"Nested model sections in {path}")
                current = match[1]
                matches += current == section
                continue
            match = section_end.fullmatch(line) or spice_library_end.fullmatch(line)
            if match:
                if current is None or match[1] not in (None, current):
                    raise ValueError(f"Unmatched model endsection in {path}")
                current = None
                continue
            if section is not None and current is not None and current != section:
                continue
            match = directives.fullmatch(line)
            if match:
                keyword, tail = match.groups()
                tokens = shlex.split(tail)
                child_section = None
                if len(tokens) == 2 and keyword.lower() == ".lib":
                    child_section = tokens[1]
                elif len(tokens) > 1:
                    option = re.fullmatch(r"section\s*=\s*(\w+)", " ".join(tokens[1:]), re.I)
                    if not option:
                        raise ValueError(f"Unsupported model include options in {path}")
                    child_section = option[1]
                if not tokens:
                    raise ValueError(f"Missing include target in {path}")
                yield include(path, tokens[0]), child_section
        if block_comment or current is not None or section is not None and matches != 1:
            raise ValueError(f"Expected one complete model section {section!r} in {path}")

    def check_layermap(stream, digest, rows):
        actual = {}
        for raw in iter(lambda: stream.readline(8193), b""):
            if len(raw) > 8192:
                raise ValueError("Layermap line exceeds the inspection limit")
            digest.update(raw)
            match = re.match(rb"^\s*(\w+)\s+(\w+)\s+(\d{1,6})\s+(\d{1,6})(?:\s|$)", raw)
            if match:
                key = (match[1] + b"/" + match[2]).decode("ascii")
                if key in rows:
                    pair = [int(match[3]), int(match[4])]
                    if actual.setdefault(key, pair) != pair:
                        raise ValueError(f"Layermap has conflicting entries for {key}")
        if actual != rows:
            raise ValueError("Declared pin and routing layers differ from the selected layermap")

    def pv_dependencies(stream, digest, path, request):
        namespace = request["namespace"]
        staged_path = request.get("staged_path")
        block_comment = False
        for raw in iter(lambda: stream.readline(1024 * 1024 + 1), b""):
            if len(raw) > 1024 * 1024:
                raise ValueError(f"Calibre rule line exceeds the inspection limit: {path}")
            digest.update(raw)
            line = raw.decode("utf-8-sig", errors="replace").strip()
            if block_comment:
                _, end, line = line.partition("*/")
                if not end:
                    continue
                block_comment = False
            line = line.strip()
            if line.startswith("/*"):
                _, end, line = line.partition("*/")
                if not end:
                    block_comment = True
                    continue
                line = line.strip()
            if line.casefold().startswith(("#decrypt", "#encrypt")):
                raise ValueError(f"Opaque Calibre rule dependencies cannot be qualified: {path}")
            if not line or line.startswith(("//", "#")):
                continue
            match = re.match(r"(?i)^(?:include|source)\s+(.+)$", line)
            if not match:
                if re.search(r"(?i)(?:^|[\s;{])(?:source|include|eval|exec|load)\s+[\"$[]", line):
                    raise ValueError(f"Unsupported computed or embedded Calibre dependency: {path}")
                continue
            tokens = shlex.split(match[1].split("//", 1)[0].rstrip(" ;"), comments=True)
            if len(tokens) != 1:
                raise ValueError(f"Unsupported Calibre dependency syntax: {path}")
            literal = tokens[0]
            resolved_literal = include(path, literal)
            absolute = Path(literal).is_absolute()
            if absolute or staged_path is None:
                child = resolved_literal
                staged_child = None
            else:
                choices = set()
                for base in (PurePosixPath(staged_path).parent, PurePosixPath(".")):
                    relative = PurePosixPath(os.path.normpath(base / literal))
                    if not relative.parts or ".." in relative.parts:
                        continue
                    root, *parts = relative.parts
                    if root in namespace:
                        source = Path(namespace[root]).joinpath(*parts)
                        if source.exists():
                            choices.add((str(source), str(relative)))
                if len(choices) != 1:
                    raise ValueError(f"Calibre include is unavailable or ambiguous in the staged rule inputs: {path}")
                child, staged_child = choices.pop()
            yield child, staged_child
        if block_comment:
            raise ValueError(f"Unterminated Calibre rule comment: {path}")

    def library_mappings(cds_lib, project_root=None):
        mappings, active = {}, set()
        visits = 0

        def read_library(path):
            nonlocal visits
            target = resolve(path, project_root)
            visits += 1
            if target in active or len(active) >= 16 or visits > 64:
                raise ValueError("OA library declarations contain a cycle or exceed the dependency limit")
            active.add(target)
            with os.fdopen(open_file(target), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 256 * 1024:
                    raise ValueError(f"Invalid OA library declaration: {path}")
                remember(path, info)
                lines = stream.read(256 * 1024 + 1).decode("utf-8").splitlines()
            if project_root is None:
                queue.append({"role": "oa.cds_lib", "path": path})
            else:
                project_declarations.add(str(path))
            for line in lines:
                if not re.match(r"(?i)^\s*(DEFINE|UNDEFINE|INCLUDE|SOFTINCLUDE|COMBINE)\s", line):
                    continue
                parts = shlex.split(line, comments=True)
                verb = parts[0].upper()
                if verb == "DEFINE" and len(parts) == 3:
                    if parts[1] in oa["libraries"]:
                        location = resolve(include(Path(path), parts[2]))
                        if mappings.setdefault(parts[1], location) != location:
                            raise ValueError(f"OA library is redefined without UNDEFINE: {parts[1]}")
                elif verb == "UNDEFINE" and len(parts) == 2:
                    mappings.pop(parts[1], None)
                elif verb in ("INCLUDE", "SOFTINCLUDE") and len(parts) == 2:
                    child = include(Path(path), parts[1])
                    if verb == "INCLUDE" or Path(child).exists():
                        read_library(child)
                elif verb == "COMBINE" and len(parts) > 2:
                    if parts[1] in oa["libraries"]:
                        raise ValueError(f"Cannot directly bind a combined OA library: {parts[1]}")
                else:
                    raise ValueError(f"Malformed OA library declaration: {path}")
            active.remove(target)

        read_library(cds_lib)
        library = oa["library"]
        if mappings.keys() != set(oa["libraries"]) or mappings[library] != resolve(oa["library_path"]):
            raise ValueError("cds.lib does not uniquely bind the requested OA library and masters")
        return mappings

    def bind_library():
        mappings = library_mappings(oa["cds_lib"])
        if project_cds_lib is not None:
            project = Path(project_cds_lib)
            if project.name != "cds.lib" or not project.is_absolute() or ".." in project.parts:
                raise ValueError("Expected the actual project cds.lib path")
            project_root = project.parent.resolve(strict=True)
            if project_root == Path("/") or library_mappings(project, project_root) != mappings:
                raise ValueError("Project OA libraries differ from the admitted bindings")
        for name, location in mappings.items():
            for filename in ("libInit.il", "cdsinfo.tag", "data.dm"):
                path = location / filename
                if path.exists():
                    queue.append({"role": f"oa.library:{name}", "path": str(path)})
        lib_tech = str(mappings[oa["library"]] / "tech.db")
        queue.extend(({"role": "oa.techfile", "path": oa["techfile"]},
                      {"role": "oa.library_tech", "path": lib_tech}))
        for master in oa["masters"]:
            name, cell = master.split("/")
            for view in ("symbol", "spectre"):
                path = mappings[name] / cell / view
                queue.append({"role": f"oa.view:{master}/{view}", "path": str(path), "kind": "tree"})
        return lib_tech

    try:
        with Path("/etc/machine-id").open("rb") as stream:
            machine_id = stream.read(64).strip()
        if not re.fullmatch(rb"[0-9a-f]{32}", machine_id) or machine_id == b"0" * 32:
            raise ValueError("The EDA host has no valid machine identity")
        machine_sha256 = hashlib.sha256(b"edastack-host\0" + machine_id).hexdigest()
        allowed = tuple(Path(root).resolve(strict=True) for root in roots)
        if not allowed or any(root == Path("/") or not root.is_dir() for root in allowed):
            raise ValueError("Expected dedicated read-only roots")
        resolved_pdk_roots = set(pdk_roots)
        for root in pdk_roots:
            target = Path(root).resolve()
            if target != Path("/"):
                resolved_pdk_roots.add(str(target))
        lib_tech = bind_library() if oa else None
        while queue:
            request = queue.popleft()
            role, raw = request["role"], request["path"]
            kind, section = request.get("kind", "file"), request.get("section")
            path = Path(raw)
            try:
                target = resolve(raw)
            except FileNotFoundError:
                if kind == "qualification":
                    continue
                raise
            parents = request.get("parents", [])
            if kind in ("model", "pv_deck") and ([str(target), section] in parents or len(parents) >= 32):
                raise ValueError(f"Include closure contains a cycle or is too deep: {path}")
            key = (role, raw, kind, section, request.get("scope"), request.get("staged_path"))
            if key in visited:
                continue
            visited.add(key)
            count += 1
            if count > 8192:
                raise ValueError("Input dependency count exceeds the inspection limit")
            if kind == "auto":
                kind = "tree" if target.is_dir() else "file"
            if kind == "tree":
                if not target.is_dir():
                    raise ValueError(f"Expected input directory: {path}")
                remember(path, target.stat())
                if str(target) in parents or len(parents) >= 16:
                    raise ValueError(f"Input directory dependency contains a cycle or is too deep: {path}")
                with os.scandir(target) as children:
                    for child in children:
                        if len(queue) > 8192:
                            raise ValueError("Input directory exceeds the inspection limit")
                        if role.startswith("oa.") and (child.name.startswith(".") or
                                                        child.name.endswith((".cdslck", ".cdslck.host"))):
                            continue
                        child_kind = "tree" if child.is_dir() else "file"
                        queue.append({"role": role, "path": str(path / child.name), "kind": child_kind,
                                      "parents": [*parents, str(target)]})
                continue
            digest = hashlib.sha256()
            with os.fdopen(open_file(target), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(f"Input must be a regular, singly linked file: {path}")
                if info.st_size > 4 * 1024**3 - bytes_read:
                    raise ValueError("Input closure exceeds the byte limit")
                if kind == "executable" and not info.st_mode & 0o111:
                    raise ValueError(f"Input is not executable: {path}")
                if kind == "model":
                    for child, child_section in model_dependencies(stream, digest, path, section):
                        queue.append({"role": role, "path": child, "kind": "model", "section": child_section,
                                      "parents": [*parents, [str(target), section]]})
                elif kind == "pv_deck":
                    for child, staged in pv_dependencies(stream, digest, path, request):
                        queue.append({**request, "role": f"pv.include:{request['scope']}", "path": child,
                                      "staged_path": staged, "parents": [*parents, [str(target), None]]})
                elif kind == "layermap":
                    check_layermap(stream, digest, request["layers"])
                elif kind == "qualification":
                    if info.st_size > 128 * 1024:
                        raise ValueError("Site qualification metadata exceeds the inspection limit")
                    content = stream.read(128 * 1024 + 1)
                    digest.update(content)
                    evidence = json.loads(content)
                    tools = evidence.get("tools") if isinstance(evidence, dict) else None
                    if isinstance(tools, dict):
                        checked_tools = {row["role"].removeprefix("tool.") for row in requests if row["kind"] == "executable"}
                        for name in sorted(checked_tools):
                            item = tools.get(name)
                            if not isinstance(item, dict):
                                continue
                            for phase in ("license", "execution"):
                                record = item.get(phase)
                                if isinstance(record, dict) and isinstance(record.get("receipt_path"), str):
                                    queue.append({"role": f"site.receipt:{name}/{phase}", "path": record["receipt_path"]})
                            execution = item.get("execution")
                            if name == "calibre" and isinstance(execution, dict):
                                for group in ("runs", "xrc"):
                                    records = execution.get(group)
                                    if not isinstance(records, dict):
                                        continue
                                    for label, record in records.items():
                                        if isinstance(record, dict) and isinstance(record.get("receipt_path"), str):
                                            queue.append({"role": f"site.phase:{group}/{label}", "path": record["receipt_path"],
                                                          "kind": "phase_receipt"})
                elif kind == "phase_receipt":
                    if not 0 < info.st_size <= 128 * 1024:
                        raise ValueError("PV phase receipt has an invalid size")
                    content = stream.read(128 * 1024 + 1)
                    digest.update(content)
                    record = json.loads(content)
                    if not isinstance(record, dict):
                        raise ValueError("PV phase receipt must be an object")
                    fields = ("schema_version", "phase", "tool_sha256", "input_closure_sha256", "exit_code",
                              "execution_status", "verification_status", "termination_verified", "checker_sha256",
                              "connectivity_sha256", "ground", "terminal_markers", "required_outputs")
                    phases[role] = {field: record[field] for field in fields if field in record}
                else:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(block)
                if signature(info) != signature(os.fstat(stream.fileno())):
                    raise ValueError(f"Input changed while hashing: {path}")
            bytes_read += info.st_size
            if bytes_read > 4 * 1024**3:
                raise ValueError("Input closure exceeds the byte limit")
            remember(path, info)
            row = {"role": role, "resolved_path": str(target), "bytes": info.st_size, "sha256": digest.hexdigest()}
            if inputs.setdefault((role, str(target)), row) != row:
                raise ValueError(f"Input changed during inspection: {path}")
            aliases.setdefault(role, {})[raw] = row["sha256"]
            if raw != str(target):
                symlinks.setdefault(role, {})[raw] = str(target)
        for path, expected in stamps.items():
            extra_root = Path(project_cds_lib).parent.resolve(strict=True) if path in project_declarations else None
            if signature(resolve(path, extra_root).stat()) != expected:
                raise ValueError(f"Input changed during inspection: {path}")
        for request in requests:
            if request.get("kind") in ("tree", "auto") and not any(
                    row["role"] == request["role"] for row in inputs.values()):
                raise ValueError(f"Required input directory has no files: {request['path']}")
        if oa:
            if aliases["oa.library_tech"][lib_tech] != aliases["oa.techfile"][oa["techfile"]]:
                raise ValueError("The selected tech.db differs from the bound OA library tech.db")
            for master in oa["masters"]:
                if not all(f"oa.view:{master}/{view}" in aliases for view in ("symbol", "spectre")):
                    raise ValueError(f"Missing required OA master view contents: {master}")
    except (OSError, ValueError, RuntimeError) as exc:
        return {"error": str(exc)}
    return {"inputs": [inputs[key] for key in sorted(inputs)], "aliases": aliases, "symlinks": symlinks,
            "machine_sha256": machine_sha256, "resolved_pdk_roots": sorted(resolved_pdk_roots),
            "qualification": evidence, "phase_receipts": phases}


_SSH_CONFIG_ALIAS_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_COMMERCIAL_EDA_TOOLS = ("virtuoso", "spectre", "calibre")
_OPEN_EDA_TOOLS = ("ngspice", "klayout")


def discover_ssh_config_aliases(ssh_config: Path | str | None = None) -> list[str]:
    """Read concrete SSH host aliases from `~/.ssh/config` (skipping wildcards)."""
    path = Path(ssh_config).expanduser() if ssh_config is not None else (Path.home() / ".ssh" / "config")
    try:
        if not path.is_file():
            return []
        text = path.read_text(encoding="utf-8", errors="replace")[:512 * 1024]
    except OSError:
        return []
    aliases: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.match(r"(?i)^Host(?:\s+|=)(.+)$", line)
        if not match:
            continue
        for token in match.group(1).split():
            if any(ch in token for ch in ("*", "?", "!", "/")):
                continue
            if _SSH_CONFIG_ALIAS_RE.fullmatch(token) and token not in seen:
                seen.add(token)
                aliases.append(token)
    return aliases


def detect_local_open_eda_tools(path_env: str | None = None) -> dict[str, str]:
    """Detect lightweight local open-source EDA tools on PATH."""
    found: dict[str, str] = {}
    for name in _OPEN_EDA_TOOLS:
        located = shutil.which(name, path=path_env)
        if located:
            found[name] = located
    return found


def recommend_deployment_mode(
    *,
    scan_roots: list[str] | tuple[str, ...] = (),
    pdk_roots: list[str] | tuple[str, ...] = (),
    max_depth: int = 4,
    ssh_config: Path | str | None = None,
    runner=None,
    probe_fn=None,
    open_tools: dict[str, str] | None = None,
    port: int = 18440,
) -> dict:
    """Probe the local host and recommend Mode A (`local`), Mode B (`ssh`), or Mode C (`ssh -L`).

    1. Local commercial EDA (`virtuoso`/`spectre`/`calibre`) + PDK candidates -> recommends `local`.
    2. Only open-source tools (`ngspice`/`klayout`) locally + `~/.ssh/config` aliases -> returns dual
       options (`ssh` for commercial EDA on remote host vs `local` for lightweight open-EDA flow).
    3. No local EDA tools -> recommends `ssh` (listing discovered SSH aliases) + Mode C port-forward hint.
    """
    from .settings import configured_readonly_prefixes

    default_roots = [
        p for p in dict.fromkeys((*configured_readonly_prefixes(), "/opt/pdk", "/opt", "/usr/local", "/pdk", "/pdks", "/tools", os.environ.get("CDSHOME"), os.environ.get("MGC_HOME")))
        if p and Path(p).is_dir()
    ]
    roots = _roots(scan_roots) if scan_roots else _roots(default_roots)
    explicit_pdk = _roots(pdk_roots) if pdk_roots else []
    probe_error: str | None = None
    inventory: dict = {}
    try:
        if probe_fn is not None:
            inventory = probe_fn(roots, explicit_pdk, max_depth)
        else:
            inventory = run_host_probe(
                _host_inventory,
                (roots, explicit_pdk, max_depth, False, None, True),
                ssh_alias=None,
                timeout=15,
                runner=runner,
            )
    except (ProbeUnavailable, OSError, ValueError) as exc:
        probe_error = str(exc)
        inventory = {}

    tools_map = inventory.get("tools") if isinstance(inventory.get("tools"), dict) else {}
    commercial_tools = {
        name: rows for name in _COMMERCIAL_EDA_TOOLS
        if (rows := tools_map.get(name))
    }
    pdk_signals = (
        len(inventory.get("oa_techlibs") or ())
        + len(inventory.get("spectre_models") or ())
        + len(inventory.get("calibre_decks") or ())
        + len(inventory.get("pdk_candidates") or ())
    )
    has_commercial = bool(commercial_tools)
    has_pdk = pdk_signals > 0
    local_open = dict(open_tools) if open_tools is not None else detect_local_open_eda_tools()
    has_open_sim = "ngspice" in local_open
    ssh_aliases = discover_ssh_config_aliases(ssh_config)
    sample_host = ssh_aliases[0] if ssh_aliases else "<eda-server>"
    mode_c_hint = f"ssh -N -L {int(port)}:127.0.0.1:{int(port)} {sample_host}"

    options: list[dict] = []
    dual_options = False
    if has_commercial and has_pdk:
        recommended_mode = "local"
        recommended_backend = "local"
        reason = "Local commercial EDA tools and PDK candidates detected; Mode A (local native) recommended."
        options.append({
            "mode": "local",
            "label": "Mode A: Local Native (LocalNativeBackend)",
            "execution_backend": "local",
            "host_profile": {"kind": "local", "ssh_alias": None},
            "recommended": True,
        })
        if ssh_aliases:
            options.append({
                "mode": "ssh",
                "label": "Mode B: Remote SSH",
                "execution_backend": "local_ssh",
                "ssh_aliases": ssh_aliases,
                "recommended": False,
            })
    elif has_open_sim and ssh_aliases:
        recommended_mode = "ssh"
        recommended_backend = "local_ssh"
        dual_options = True
        reason = (
            "Only open-source EDA tools found locally while SSH host aliases are configured; "
            "choose Mode B (ssh) for remote commercial EDA or Mode A (local) for open-EDA."
        )
        options.extend([
            {
                "mode": "ssh",
                "label": "Mode B: Remote SSH (Commercial EDA)",
                "execution_backend": "local_ssh",
                "ssh_aliases": ssh_aliases,
                "recommended": True,
            },
            {
                "mode": "local",
                "label": "Mode A: Local Lightweight Open-EDA",
                "execution_backend": "local",
                "host_profile": {"kind": "local", "ssh_alias": None},
                "open_eda_tools": sorted(local_open),
                "recommended": False,
            },
        ])
    elif has_open_sim:
        recommended_mode = "local"
        recommended_backend = "local"
        reason = "Local open-source EDA tools detected with no SSH host aliases configured; Mode A (local) selected."
        options.append({
            "mode": "local",
            "label": "Mode A: Local Lightweight Open-EDA",
            "execution_backend": "local",
            "host_profile": {"kind": "local", "ssh_alias": None},
            "open_eda_tools": sorted(local_open),
            "recommended": True,
        })
    else:
        recommended_mode = "ssh"
        recommended_backend = "local_ssh"
        reason = (
            "No local commercial EDA + PDK or open-source EDA tools detected; "
            "Mode B (ssh) or Mode C (remote local + ssh -L port forward) recommended."
        )
        options.append({
            "mode": "ssh",
            "label": "Mode B: Remote SSH",
            "execution_backend": "local_ssh",
            "ssh_aliases": ssh_aliases,
            "recommended": True,
        })

    return {
        "schema_version": 1,
        "recommended_mode": recommended_mode,
        "mode": recommended_mode,
        "execution_backend": recommended_backend,
        "dual_options": dual_options,
        "reason": reason,
        "options": options,
        "ssh_aliases": ssh_aliases,
        "detected_commercial_tools": sorted(commercial_tools),
        "detected_open_tools": sorted(local_open),
        "pdk_candidates_count": pdk_signals,
        "mode_c_port_forward_hint": mode_c_hint,
        **({"probe_error": probe_error} if probe_error else {}),
    }
