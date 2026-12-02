"""Offline PVT, Monte Carlo, and transistor operating-point verification.

The helpers in this module deliberately operate on plain Python values.  A
native simulator can therefore write a small JSON/CSV receipt and the same
receipt can be checked on a machine that does not have a PDK or a simulator
installed.  The module does not open a network connection or assume a
particular vendor's result format.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import csv
import json
import math
from pathlib import Path
import re
import shlex
from statistics import fmean, median, stdev
import subprocess
import tempfile
from typing import Any, Iterable, Mapping, Sequence
import uuid

from .host_target import LocalHostTarget, is_local_host_token, resolve_default_spectre_host


DEFAULT_CORNER_MAPS: dict[str, dict[str, str]] = {
    "generic": {
        "TT": "tt",
        "SS": "ss",
        "FF": "ff",
        "SF": "sf",
        "FS": "fs",
    },
}

_PROCESS_CORNERS = ("TT", "SS", "FF", "SF", "FS")

_DEFAULT_SSH_HOST = resolve_default_spectre_host()


def _completed_value(result: Any, name: str, default: Any = None) -> Any:
    """Read a subprocess result from both CompletedProcess and test doubles."""
    if isinstance(result, Mapping):
        return result.get(name, default)
    return getattr(result, name, default)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _quote_remote(value: Any) -> str:
    return shlex.quote(str(value))


def _local_spectre_run(
    deck: str,
    *,
    kind: str,
    host: str,
    timeout: float = 180.0,
    extra_args: Sequence[str] = (),
    files: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Execute one isolated Spectre deck directly on the local host (zero SSH)."""
    token = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(kind).strip().lower()) or "run"
    target = LocalHostTarget()
    errors: list[str] = []
    execute_result: Any = None
    run_dir_str = ""
    with tempfile.TemporaryDirectory(prefix=f"edastack_v15_{token}_") as temp_dir:
        run_dir_str = temp_dir
        staged: dict[str, bytes | str | Path] = {"input.scs": deck}
        if files:
            for relative_name, content in files.items():
                relative = Path(str(relative_name))
                if relative.is_absolute() or ".." in relative.parts:
                    errors.append(f"invalid staged filename {relative_name!r}")
                    break
                staged[str(relative)] = _as_text(content)
        if not errors:
            try:
                target.stage_files(staged, temp_dir)
            except Exception as exc:
                errors.append(f"Spectre deck staging failed: {exc}")
        if not errors:
            remote_timeout = _finite_number(timeout, "timeout")
            if remote_timeout <= 0:
                raise ValueError("timeout must be positive")
            timeout_str = f"{remote_timeout:g}s"
            local_timeout = remote_timeout + 8.0
            extra_cli = (" " + " ".join(_quote_remote(item) for item in extra_args)) if extra_args else ""
            kill_pattern = f"[{temp_dir[0]}]{temp_dir[1:]}" if temp_dir else temp_dir
            run_command = "; ".join(
                (
                    "set -u",
                    f"d={_quote_remote(temp_dir)}",
                    "tp=''",
                    "trap 'if [ -n \"$tp\" ]; then kill -TERM \"$tp\" 2>/dev/null || true; wait \"$tp\" 2>/dev/null || true; fi' HUP INT TERM",
                    's="${ANALOG_COPILOT_SITE_SPECTRE_BIN:-${EDASTACK_SPECTRE_BIN:-}}"; '
                    'if [ -z "$s" ] || [ ! -x "$s" ]; then s=$(command -v spectre 2>/dev/null || true); fi; '
                    'if [ -z "$s" ] && [ -x "$HOME/bin/spectre" ]; then s="$HOME/bin/spectre"; fi',
                    "if [ -z \"$s\" ]; then echo 'spectre launcher not found' >&2; exit 127; fi",
                    "cd \"$d\"",
                    f"/usr/bin/timeout -k 5s {timeout_str} \"$s\" -format psfascii -raw \"$d/result.raw\" +log \"$d/spectre.log\"{extra_cli} \"$d/input.scs\" & tp=$!; wait \"$tp\"",
                    "rc=$?",
                    "for f in $(find result.raw -type f 2>/dev/null | sort); do "
                    "printf '\\n@@PSF_FILE:%s@@\\n' \"${f#result.raw/}\"; cat \"$f\"; done",
                    "if [ -f spectre.log ]; then printf '\\n@@SPECTRE_LOG@@\\n'; cat spectre.log; fi",
                    "exit $rc",
                )
            )
            timed_out = False
            try:
                execute_result = target.run_cmd(
                    run_command,
                    timeout=local_timeout,
                    env=dict(env) if env else None,
                    cwd=temp_dir,
                    text=True,
                )
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                errors.append(f"Spectre execution timed out after {remote_timeout:g}s: {exc}")
                try:
                    subprocess.run(
                        ["/usr/bin/pkill", "-TERM", "-f", kill_pattern],
                        text=True,
                        capture_output=True,
                        timeout=5.0,
                        check=False,
                    )
                except Exception:
                    pass
            except Exception as exc:
                errors.append(f"Spectre execution failed: {exc}")
            if execute_result is not None and _completed_value(execute_result, "returncode", 1) != 0:
                rc = _completed_value(execute_result, "returncode", 1)
                if rc in (124, 137):
                    timed_out = True
                    errors.append(f"Spectre timed out after {remote_timeout:g}s (exit code {rc})")
                else:
                    message = _as_text(_completed_value(execute_result, "stderr", ""))
                    errors.append(message or "Spectre returned a non-zero status")

    stdout = _as_text(_completed_value(execute_result, "stdout", ""))
    stderr = _as_text(_completed_value(execute_result, "stderr", ""))
    return {
        "status": "passed" if not errors else "failed",
        "verification_status": "passed" if not errors else "failed",
        "returncode": _completed_value(execute_result, "returncode", None),
        "timed_out": timed_out if "timed_out" in locals() else False,
        "stdout": stdout,
        "stderr": stderr,
        "stage_stdout": "",
        "stage_stderr": "",
        "remote_dir": run_dir_str,
        "ssh_host": host,
        "kind": token,
        "errors": errors,
    }


def _remote_spectre_run(
    deck: str,
    *,
    kind: str,
    ssh_host: str | None = None,
    timeout: float = 180.0,
    extra_args: Sequence[str] = (),
    files: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Stage and execute one isolated Spectre deck locally or over SSH.

    When ``ssh_host`` resolves to a local token (``"local"``, ``"localhost"``,
    ``"127.0.0.1"``) or ``EDASTACK_DEPLOYMENT_MODE=local``, execution runs
    directly in a local ``TemporaryDirectory`` via ``LocalHostTarget`` with
    zero SSH invocations.  Otherwise it uses ``/usr/bin/ssh`` with guaranteed
    remote cleanup.
    """
    if not isinstance(deck, str) or not deck.strip():
        raise ValueError("Spectre deck must be non-empty text")
    host = resolve_default_spectre_host(ssh_host)
    if not host or any(char.isspace() for char in host):
        raise ValueError("ssh_host must be a non-empty host token")
    if is_local_host_token(host):
        return _local_spectre_run(
            deck,
            kind=kind,
            host=host,
            timeout=timeout,
            extra_args=extra_args,
            files=files,
            env=env,
        )
    remote_timeout = _finite_number(timeout, "timeout")
    if remote_timeout <= 0:
        raise ValueError("timeout must be positive")
    timeout_str = f"{remote_timeout:g}s"
    local_timeout = remote_timeout + 8.0
    cleanup_timeout = max(15.0, min(local_timeout, 60.0))
    token = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(kind).strip().lower()) or "run"
    remote_dir = f"/tmp/edastack_v15_{token}_{uuid.uuid4().hex}"
    deck_path = f"{remote_dir}/input.scs"
    stage_command = f"mkdir -p {_quote_remote(remote_dir)} && cat > {_quote_remote(deck_path)}"
    environment = " ".join(f"{_quote_remote(key)}={_quote_remote(value)}" for key, value in (env or {}).items())
    env_prefix = f"env {environment} " if environment else ""
    extra_cli = (" " + " ".join(_quote_remote(item) for item in extra_args)) if extra_args else ""
    run_command = "; ".join(
        (
            "set -u",
            f"d={_quote_remote(remote_dir)}",
            "tp=''",
            "trap 'if [ -n \"$tp\" ]; then kill -TERM \"$tp\" 2>/dev/null || true; wait \"$tp\" 2>/dev/null || true; fi' HUP INT TERM",
            's="${ANALOG_COPILOT_SITE_SPECTRE_BIN:-${EDASTACK_SPECTRE_BIN:-}}"; '
            'if [ -z "$s" ] || [ ! -x "$s" ]; then s=$(command -v spectre 2>/dev/null || true); fi; '
            'if [ -z "$s" ] && [ -x "$HOME/bin/spectre" ]; then s="$HOME/bin/spectre"; fi',
            "if [ -z \"$s\" ]; then echo 'spectre launcher not found' >&2; exit 127; fi",
            "cd \"$d\"",
            f"/usr/bin/timeout -k 5s {timeout_str} {env_prefix}\"$s\" -format psfascii -raw \"$d/result.raw\" +log \"$d/spectre.log\"{extra_cli} \"$d/input.scs\" & tp=$!; wait \"$tp\"",
            "rc=$?",
            "for f in $(find result.raw -type f 2>/dev/null | sort); do "
            "printf '\\n@@PSF_FILE:%s@@\\n' \"${f#result.raw/}\"; cat \"$f\"; done",
            "if [ -f spectre.log ]; then printf '\\n@@SPECTRE_LOG@@\\n'; cat spectre.log; fi",
            "exit $rc",
        )
    )
    cleanup_command = f"rm -rf -- {_quote_remote(remote_dir)}"
    kill_pattern = f"[{remote_dir[0]}]{remote_dir[1:]}"
    kill_command = (
        f"pkill -TERM -f {_quote_remote(kill_pattern)} 2>/dev/null || true; "
        f"sleep 1; "
        f"pkill -KILL -f {_quote_remote(kill_pattern)} 2>/dev/null || true"
    )
    stage_result: Any = None
    execute_result: Any = None
    timed_out = False
    errors: list[str] = []
    try:
        try:
            stage_result = subprocess.run(
                ["/usr/bin/ssh", host, stage_command],
                input=deck,
                text=True,
                capture_output=True,
                timeout=local_timeout,
                check=False,
            )
        except Exception as exc:
            errors.append(f"Spectre deck staging failed: {exc}")
        if not errors and _completed_value(stage_result, "returncode", 1) != 0:
            errors.append(_as_text(_completed_value(stage_result, "stderr", "")) or "Spectre deck staging failed")
        if not errors and files:
            for relative_name, content in files.items():
                relative = Path(str(relative_name))
                if relative.is_absolute() or ".." in relative.parts:
                    errors.append(f"invalid staged filename {relative_name!r}")
                    break
                file_command = f"mkdir -p {_quote_remote(remote_dir + '/' + str(relative.parent))} && cat > {_quote_remote(remote_dir + '/' + str(relative))}"
                try:
                    staged = subprocess.run(
                        ["/usr/bin/ssh", host, file_command],
                        input=_as_text(content),
                        text=True,
                        capture_output=True,
                        timeout=local_timeout,
                        check=False,
                    )
                except Exception as exc:
                    errors.append(f"staging {relative_name} failed: {exc}")
                    break
                if _completed_value(staged, "returncode", 1) != 0:
                    errors.append(_as_text(_completed_value(staged, "stderr", "")) or f"staging {relative_name} failed")
                    break
        if not errors:
            try:
                execute_result = subprocess.run(
                    ["/usr/bin/ssh", host, run_command],
                    text=True,
                    capture_output=True,
                    timeout=local_timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                errors.append(f"Spectre execution timed out after {remote_timeout:g}s: {exc}")
                try:
                    subprocess.run(
                        ["/usr/bin/ssh", host, kill_command],
                        text=True,
                        capture_output=True,
                        timeout=15.0,
                        check=False,
                    )
                except Exception as kill_exc:
                    errors.append(f"remote zombie cleanup failed: {kill_exc}")
            except Exception as exc:
                errors.append(f"Spectre execution failed: {exc}")
            if execute_result is not None and _completed_value(execute_result, "returncode", 1) != 0:
                rc = _completed_value(execute_result, "returncode", 1)
                if rc in (124, 137):
                    timed_out = True
                    errors.append(f"Spectre timed out on {host} after {remote_timeout:g}s (exit code {rc})")
                else:
                    message = _as_text(_completed_value(execute_result, "stderr", ""))
                    errors.append(message or "Spectre returned a non-zero status")
    finally:
        try:
            cleanup = subprocess.run(
                ["/usr/bin/ssh", host, cleanup_command],
                text=True,
                capture_output=True,
                timeout=cleanup_timeout,
                check=False,
            )
            if _completed_value(cleanup, "returncode", 0) != 0:
                errors.append(_as_text(_completed_value(cleanup, "stderr", "")) or "remote cleanup failed")
        except Exception as exc:
            errors.append(f"remote cleanup failed: {exc}")

    stdout = _as_text(_completed_value(execute_result, "stdout", ""))
    stderr = _as_text(_completed_value(execute_result, "stderr", ""))
    return {
        "status": "passed" if not errors else "failed",
        "verification_status": "passed" if not errors else "failed",
        "returncode": _completed_value(execute_result, "returncode", None),
        "timed_out": timed_out,
        "stdout": stdout,
        "stderr": stderr,
        "stage_stdout": _as_text(_completed_value(stage_result, "stdout", "")),
        "stage_stderr": _as_text(_completed_value(stage_result, "stderr", "")),
        "remote_dir": remote_dir,
        "ssh_host": host,
        "kind": token,
        "errors": errors,
    }


def _extract_psf_documents(text: Any) -> list[tuple[str, str]]:
    """Extract labelled PSF ASCII files from a bridge response.

    The native bridge prints ``@@PSF_FILE:name@@`` delimiters.  A plain PSF
    document is accepted as well, which is convenient for captured fixtures
    and older bridge wrappers that return one file directly.
    """
    raw = _as_text(text)
    if not raw.strip():
        return []
    matches = list(re.finditer(r"@@PSF_FILE:([^@\n]+)@@\s*\n?", raw))
    if matches:
        documents: list[tuple[str, str]] = []
        for index, match in enumerate(matches):
            start = match.end()
            end = matches[index + 1].start() if index + 1 < len(matches) else len(raw)
            documents.append((match.group(1).strip(), raw[start:end].strip()))
        return [(name, value) for name, value in documents if value]
    if "HEADER" in raw and "VALUE" in raw:
        return [("stdout.psf", raw[raw.find("HEADER"):])]
    return [("stdout.txt", raw)]


def _float_token(value: Any) -> float | None:
    text = _as_text(value).strip().strip(",;")
    text = text.strip("()")
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _parse_psf_ascii(text: Any) -> dict[str, Any]:
    """Parse the scalar/swept subset emitted by Spectre 26.1 ``psfascii``."""
    raw = _as_text(text)
    lines = raw.splitlines()
    sections: dict[str, int] = {}
    for index, line in enumerate(lines):
        marker = line.strip()
        if marker in {"HEADER", "TYPE", "SWEEP", "TRACE", "VALUE", "END"}:
            sections[marker] = index
    if "VALUE" not in sections:
        return {}
    sweep_name: str | None = None
    if "SWEEP" in sections:
        start = sections["SWEEP"] + 1
        end = min((value for key, value in sections.items() if value > sections["SWEEP"]), default=sections["VALUE"])
        for line in lines[start:end]:
            found = re.search(r'"([^"]+)"', line)
            if found:
                sweep_name = found.group(1)
                break

    trace_names: list[str] = []
    if "TRACE" in sections:
        start = sections["TRACE"] + 1
        end = min((value for key, value in sections.items() if value > sections["TRACE"]), default=sections["VALUE"])
        for line in lines[start:end]:
            found = re.match(r'^\s*"([^" ]+)"\s+(?:"[^"]*"|[A-Z]+)', line)
            if found and found.group(1).strip().lstrip().isdigit() is False:
                trace_names.append(found.group(1))

    values_start = sections["VALUE"] + 1
    values_end = sections.get("END", len(lines))
    value_lines = lines[values_start:values_end]
    scalar: dict[str, Any] = {}
    series: dict[str, list[float]] = {}
    current: dict[str, float] = {}
    axis_values: list[float] = []
    in_struct: tuple[str, str] | None = None
    struct_numbers: list[Any] = []
    in_prop_depth = 0

    def flush_snapshot() -> None:
        if sweep_name is None or not axis_values:
            return
        for key, value in current.items():
            series.setdefault(key, []).append(value)
        for key in list(series):
            while len(series[key]) < len(axis_values):
                series[key].append(series[key][-1] if series[key] else math.nan)

    for line in value_lines:
        stripped = line.strip()
        if not stripped:
            continue
        if in_prop_depth > 0:
            in_prop_depth += stripped.count("(") - stripped.count(")")
            if in_prop_depth < 0:
                in_prop_depth = 0
            continue
        if in_struct is not None:
            if stripped.startswith(")"):
                instance, struct_name = in_struct
                fields = _psf_struct_fields(raw, struct_name)
                for field_name, value in zip(fields, struct_numbers):
                    scalar[f"{instance}:{field_name}"] = value
                in_struct = None
                struct_numbers = []
                continue
            number = _float_token(stripped)
            if number is None:
                quoted = re.match(r'^"([^"]*)"', stripped)
                number = quoted.group(1) if quoted else stripped.split()[0]
            struct_numbers.append(number)
            continue
        struct_start = re.match(r'^\s*"([^"]+)"\s+"([^"]+)"\s+\($', stripped)
        if struct_start:
            in_struct = (struct_start.group(1), struct_start.group(2))
            struct_numbers = []
            continue
        match = re.match(r'^\s*"([^"]+)"\s+(?:(?:"[^"]+")\s+)?(.+?)\s*$', stripped)
        if not match:
            # MC print tables commonly use ``run value`` or ``run,value``.
            columns = [item for item in re.split(r"[,\s]+", stripped) if item]
            if len(columns) >= 2 and _float_token(columns[-1]) is not None:
                scalar.setdefault("samples", []).append(_float_token(columns[-1]))
            continue
        key, raw_value = match.groups()
        if " PROP(" in raw_value:
            prop_tail = raw_value.split(" PROP", 1)[1]
            delta = prop_tail.count("(") - prop_tail.count(")")
            if delta > 0:
                in_prop_depth = delta
        raw_value = raw_value.split(" PROP", 1)[0].strip()
        complex_match = re.match(r'^\(\s*([^\s()]+)\s+([^\s()]+)\s*\)', raw_value)
        value: Any
        if complex_match:
            value = complex(float(complex_match.group(1)), float(complex_match.group(2)))
        else:
            value = _float_token(raw_value)
            if value is None:
                value = raw_value.strip('"')
        if sweep_name is not None and key == sweep_name:
            flush_snapshot()
            axis_values.append(float(value))
            current = {}
        else:
            current[key] = value if isinstance(value, (int, float)) else value
            scalar[key] = value
    flush_snapshot()
    if sweep_name is not None and axis_values:
        output: dict[str, Any] = {sweep_name: axis_values}
        output.update(series)
        # Preserve one-point scalar values for consumers that only request a
        # named branch and make trace aliases available when TRACE names exist.
        for key in trace_names:
            if key in scalar and key not in output:
                output[key] = [scalar[key]]
        return output
    return scalar


def _psf_struct_fields(raw: str, struct_name: str) -> list[str]:
    match = re.search(rf'"{re.escape(struct_name)}"\s+STRUCT\(', raw)
    if not match:
        return []
    start = match.end()
    fields: list[str] = []
    depth = 1
    in_quote = False
    line_start_depth = 1
    line_buf: list[str] = []
    for ch in raw[start:]:
        if ch == "\n":
            line = "".join(line_buf)
            line_buf.clear()
            if line_start_depth == 1:
                m = re.match(r'^\s*"([^"]+)"\s+[A-Z]+', line)
                if m:
                    fields.append(m.group(1))
            line_start_depth = depth
            continue
        if line_start_depth == 1:
            line_buf.append(ch)
        if ch == '"':
            in_quote = not in_quote
        if not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    line = "".join(line_buf)
                    if line_start_depth == 1:
                        m = re.match(r'^\s*"([^"]+)"\s+[A-Z]+', line)
                        if m:
                            fields.append(m.group(1))
                    break
    return fields


# Stable public spellings for fixture readers and callers that do not need the
# bridge itself.
parse_spectre_psf_ascii = _parse_psf_ascii
parse_psf_ascii = _parse_psf_ascii


def _normalise_signal_name(name: Any) -> str:
    text = _as_text(name).strip().lower()
    text = text.replace("/", "")
    text = re.sub(r"^v\(([^)]+)\)$", r"\1", text)
    text = re.sub(r"^i\(([^)]+)\)$", r"i(\1)", text)
    return text


def _find_signal(data: Mapping[str, Any], *names: str) -> Any:
    wanted = {_normalise_signal_name(name) for name in names}
    for key, value in data.items():
        if _normalise_signal_name(key) in wanted:
            return value
    for key, value in data.items():
        candidate = _normalise_signal_name(key)
        if any(target in candidate for target in wanted):
            return value
    return None


def _native_version(text: str) -> str | None:
    for pattern in (
        r"(?im)^\s*(?:(?:spectre|aps)\s+)?(?:version|release)\s*[:=]?\s*(\d+\.\d+(?:\.\d+)?)",
        r"(?im)\b(?:spectre|aps)\b[^\n]*?\b(?:version|release)\b\s*[:=]?\s*(\d+\.\d+(?:\.\d+)?)",
        r'(?im)^\s*"version"\s+"(\d+\.\d+(?:\.\d+)?)',
        r"(?im)^\s*(?:spectre|aps)(?:\s+\(R\))?\s+(\d+\.\d+\.\d+)",
    ):
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return None


def _native_log_summary(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    selected = [line for line in lines if re.search(r"(?i)(?:spectre completes|errors?|warnings?|license|version|fatal)", line)]
    return " | ".join(selected[-8:])[:2000]


def _default_mos_models(pdk: str, pdk_profile: Any | None = None) -> tuple[str, str, bool]:
    try:
        profile = _resolve_profile(pdk, pdk_profile)
        roles = (profile.device_targets or {}).get("roles", {}) if profile is not None else {}
        n_master = str((roles.get("nmos") or {}).get("master", "")).split("/")[-1]
        p_master = str((roles.get("pmos") or {}).get("master", "")).split("/")[-1]
        composite = bool(profile is not None and profile.spectre.get("include_style") == "composite_parallel")
        if n_master and p_master:
            return n_master, p_master, composite
        return "nch", "pch", composite
    except Exception:
        return "nch", "pch", False


def _pvt_default_body(pdk: str, vdd: float) -> str:
    nch, pch, composite = _default_mos_models(pdk)
    if composite:
        mn_w, mp_w, dev_l = "2u", "5u", "0.06u"
        return "\n".join(
            (
                "parameters vin_bias=vdd/2",
                "VDD (vdd 0) vsource dc=vdd",
                "VIN (vin 0) vsource dc=vin_bias",
                "VBIAS (vbias 0) vsource dc=0.75*vdd",
                f"MN0 (out vin 0 0) {nch} w={mn_w} l={dev_l}",
                f"MP0 (out vin vdd vdd) {pch} w={mp_w} l={dev_l}",
                f"MBIAS (vdd vbias 0 0) {nch} w=0.5u l=0.2u",
                "save out VDD:p",
                "dc dc param=vin_bias start=0 stop=vdd step=vdd/32",
            )
        )
    mn_w, mp_w, dev_l = "1u", "2u", "0.06u"
    return "\n".join(
        (
            "parameters vin_bias=vdd/2",
            "VDD (vdd 0) vsource dc=vdd",
            "VIN (vin 0) vsource dc=vin_bias",
            f"MN0 (out vin 0 0) {nch} w={mn_w} l={dev_l}",
            f"MP0 (out vin vdd vdd) {pch} w={mp_w} l={dev_l}",
            "save out VDD:p",
            "dc dc param=vin_bias start=0 stop=vdd step=vdd/32",
        )
    )


def _dcop_default_body(pdk: str, vdd: float) -> str:
    nch, pch, _ = _default_mos_models(pdk)
    return "\n".join(
        (
            "VDD (vdd 0) vsource dc=vdd",
            "VIN (vin 0) vsource dc=vdd/2",
            f"MN0 (out vin 0 0) {nch} w=1u l=0.06u",
            f"MP0 (out vin vdd vdd) {pch} w=2u l=0.06u",
            "dcOp dc",
            "dcOpInfo info what=oppoint where=rawfile",
            "save out VDD:p",
        )
    )


def _coerce_netlist(netlist: Any) -> str | None:
    if netlist is None:
        return None
    if isinstance(netlist, Mapping):
        for key in ("netlist", "deck", "body", "dut", "source"):
            if key in netlist:
                return _coerce_netlist(netlist[key])
        raise ValueError("custom netlist mapping needs netlist/deck/body/dut/source")
    if isinstance(netlist, Path):
        return netlist.read_text(encoding="utf-8")
    if isinstance(netlist, str) and len(netlist) <= 1024 and "\n" not in netlist and "\r" not in netlist and "\x00" not in netlist:
        candidate = Path(netlist)
        try:
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8")
        except OSError:
            pass
    return str(netlist)


def _native_documents(bridge: Mapping[str, Any]) -> list[tuple[str, str]]:
    documents = _extract_psf_documents(bridge.get("stdout", ""))
    if not documents and bridge.get("stage_stdout"):
        documents = _extract_psf_documents(bridge.get("stage_stdout"))
    if documents:
        return documents
    return _extract_psf_documents(bridge.get("stderr", ""))


def _mc_samples_from_documents(documents: Sequence[tuple[str, str]], *, limit: int) -> list[float]:
    """Read MC family values or exported scalar print rows from PSF text."""
    # Prefer per-run MC PSF files (e.g. mc1-001_dcOp.dc) when savefamilyplots=yes produced them.
    family_docs = [
        (name, doc) for name, doc in documents
        if re.search(r"(?i)(?:^|/)mc\d*-\d+_", name)
    ]
    active_docs = family_docs or [
        (name, doc) for name, doc in documents
        if not name.lower().endswith(("logfile", ".log", ".txt"))
    ]
    preferred: list[float] = []
    fallback: list[float] = []
    table_values: list[float] = []
    for _, document in active_docs:
        parsed = _parse_psf_ascii(document)
        for key, value in parsed.items():
            lowered = _normalise_signal_name(key)
            if isinstance(value, (list, tuple)):
                numbers = [float(item) for item in value if isinstance(item, (int, float)) and math.isfinite(float(item))]
                if lowered in {"samples", "sample", "metric", "vout", "out", "gain", "idd_ua"} or any(
                    target in lowered for target in ("vout", "gain", "metric", "sample")
                ):
                    preferred.extend(numbers)
                else:
                    fallback.extend(numbers)
            elif lowered in {"sample", "metric", "vout", "out", "gain", "idd_ua"} and isinstance(value, (int, float)):
                preferred.append(float(value))
        if family_docs:
            continue
        for line in _as_text(document).splitlines():
            if re.search(r"(?i)\b(?:run|iteration|sample|mc)\b", line):
                columns = [item for item in re.split(r"[,\s:=]+", line) if item]
                numbers = [_float_token(item) for item in columns]
                numbers = [item for item in numbers if item is not None]
                if numbers:
                    preferred.append(numbers[-1])
            elif '"' not in line and len(re.findall(r"[-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?", line)) >= 2:
                columns = [item for item in re.split(r"[,\s]+", line.strip()) if item]
                if _float_token(columns[0]) is not None and _float_token(columns[-1]) is not None:
                    table_values.append(float(_float_token(columns[-1])))
    values = preferred or fallback
    if len(table_values) >= limit and len(values) < limit:
        values = table_values
    return values[:limit]


def _native_mc_body(pdk: str) -> str:
    nch, pch, _ = _default_mos_models(pdk)
    return "\n".join(
        (
            "VDD (vdd 0) vsource dc=1.2",
            "VIN (vin 0) vsource dc=0.6",
            f"MN0 (out vin 0 0) {nch} w=1u l=0.06u",
            f"MP0 (out vin vdd vdd) {pch} w=2u l=0.06u",
            "save out VDD:p",
        )
    )


def _finite_number(value: Any, field_name: str = "value") -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite")
    return number


_SI_BASE_UNITS_EXACT: frozenset[str] = frozenset({
    "V", "v", "A", "W", "w", "Hz", "hz", "HZ",
    "C", "degC", "degc", "°C", "K", "F", "H", "s", "sec", "S",
    "Ohm", "ohm", "OHM", "Ω", "dB", "db", "DB", "dBc", "dBm",
    "deg", "rad", "%", "ppm", "V/us", "V/ns", "V/s", "V/rtHz", "A/V",
})
_SI_PREFIX_MULTIPLIERS: dict[str, float] = {
    "T": 1e12,
    "G": 1e9,
    "Meg": 1e6,
    "MEG": 1e6,
    "meg": 1e6,
    "M": 1e6,
    "k": 1e3,
    "K": 1e3,
    "m": 1e-3,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
    "a": 1e-18,
}
_SI_PREFIXED_UNIT_TAILS: frozenset[str] = frozenset({
    "", "V", "v", "A", "a", "W", "w", "Hz", "hz", "HZ",
    "s", "sec", "F", "H", "Ohm", "ohm", "OHM", "Ω", "S",
    "V/rtHz", "A/rtHz", "V/s",
})
_SI_VALUE_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z%°Ωµμ/]+)?\s*$"
)
_SI_REJECT_TOKENS = frozenset({
    "nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "-infinity",
    "null", "none", "n/a", "na", "eval err", "eval_err", "eval error", "sim err",
})


def _parse_si_value(value: Any) -> float | None:
    """Parse a plain number or SI-prefixed / unit-suffixed string into a finite float."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.lower() in _SI_REJECT_TOKENS:
        return None
    try:
        num = float(text)
        return num if math.isfinite(num) else None
    except ValueError:
        pass
    match = _SI_VALUE_RE.fullmatch(text)
    if not match:
        return None
    mantissa = float(match.group(1))
    suffix = match.group(2) or ""
    if not suffix:
        return mantissa if math.isfinite(mantissa) else None
    if suffix in _SI_BASE_UNITS_EXACT:
        return mantissa if math.isfinite(mantissa) else None
    # Match multi-character SPICE prefixes ("Meg"/"MEG"/"meg") before single-char prefixes.
    for prefix in ("Meg", "MEG", "meg", "T", "G", "M", "k", "K", "m", "u", "µ", "μ", "n", "p", "f", "a"):
        if suffix.startswith(prefix):
            tail = suffix[len(prefix):]
            if tail in _SI_PREFIXED_UNIT_TAILS:
                scaled = mantissa * _SI_PREFIX_MULTIPLIERS[prefix]
                return scaled if math.isfinite(scaled) else None
    return None


def _finite_si_number(value: Any, field_name: str = "value") -> float:
    parsed = _parse_si_value(value)
    if parsed is None:
        raise ValueError(f"{field_name} must be numeric (plain float or SI-unit string such as '165uA', '40M', '810mV')")
    return parsed


def _normalise_process(value: Any) -> str:
    text = str(value).strip().upper()
    aliases = {
        "TYP": "TT",
        "TYPICAL": "TT",
        "NOM": "TT",
        "NOMINAL": "TT",
        "TTG": "TT",
        "FFG": "FF",
        "SSG": "SS",
        "SNFP": "SF",
        "FNSP": "FS",
    }
    text = aliases.get(text, text)
    if text not in _PROCESS_CORNERS:
        raise ValueError(f"unsupported process corner {value!r}")
    return text


_CORNER_PROCESS_TOKENS: dict[str, str] = {
    "tt": "tt",
    "ttg": "tt",
    "typ": "tt",
    "typical": "tt",
    "nom": "tt",
    "nominal": "tt",
    "ss": "ss",
    "ssg": "ss",
    "ff": "ff",
    "ffg": "ff",
    "sf": "sf",
    "snfp": "sf",
    "fs": "fs",
    "fnsp": "fs",
}
_CORNER_IGNORABLE_TOKENS = frozenset({"top", "lib", "mos", "corner", "pvt"})
_CORNER_TEMP_EXPLICIT_RE = re.compile(
    r"^(?:t)?([mnp+-])?(\d+(?:[p.]\d+)?)c$"
    r"|^t([mnp+-])?(\d+(?:[p.]\d+)?)$"
    r"|^([mn-])(\d+(?:[p.]\d+)?)$",
    re.IGNORECASE,
)
_CORNER_VOLT_INFIX_RE = re.compile(r"^(\d+)v(\d+)$", re.IGNORECASE)
_CORNER_VOLT_P_RE = re.compile(r"^v?(\d+)p(\d+)v?$", re.IGNORECASE)
_CORNER_VOLT_SUFFIX_RE = re.compile(r"^v?(\d+(?:\.\d+)?)v$", re.IGNORECASE)
_CORNER_VOLT_PREFIX_RE = re.compile(r"^v(\d+(?:\.\d+)?)$", re.IGNORECASE)
_CORNER_BARE_NUM_RE = re.compile(r"^\d+(?:\.\d+)?$")


def parse_pvt_corner_name(name: str) -> tuple[str, float, float] | None:
    """Auto-parse engineer PVT corner names into ``(process, temp_c, vdd_v)``.

    Examples::
        "FF_125C_0p81V"    -> ("ff", 125.0, 0.81)
        "TT_m40C_0p81V"    -> ("tt", -40.0, 0.81)
        "SS_-40C_0.81V"    -> ("ss", -40.0, 0.81)
        "SF_27C_0p90V"     -> ("sf", 27.0, 0.90)
        "FS_85C_0p99V"     -> ("fs", 85.0, 0.99)
        "top_ff_125C_1v08" -> ("ff", 125.0, 1.08)
        "tt_25c_1p8v"      -> ("tt", 25.0, 1.8)
    """
    if not isinstance(name, str):
        return None
    cleaned = name.strip()
    if not cleaned:
        return None
    tokens = [tok for tok in re.split(r"[\s/_,]+", cleaned) if tok]
    if len(tokens) < 3 and "-" in cleaned:
        # Support hyphen-delimited names like "FF-125C-0p81V" while keeping "-40C" intact.
        tokens = [tok for tok in re.split(r"(?<![_\s/-])-(?!(?:\d+(?:[p.]\d+)?c?$))", cleaned) if tok]
    if len(tokens) < 3:
        return None

    process: str | None = None
    temp_c: float | None = None
    vdd_v: float | None = None
    bare_nums: list[float] = []

    for raw_tok in tokens:
        tok = raw_tok.strip()
        low = tok.lower()
        if low in _CORNER_PROCESS_TOKENS:
            if process is not None:
                return None
            process = _CORNER_PROCESS_TOKENS[low]
            continue
        if low in _CORNER_IGNORABLE_TOKENS:
            continue
        m_temp = _CORNER_TEMP_EXPLICIT_RE.fullmatch(tok)
        if m_temp:
            if temp_c is not None:
                return None
            sign = m_temp.group(1) or m_temp.group(3) or m_temp.group(5) or ""
            mag_raw = (m_temp.group(2) or m_temp.group(4) or m_temp.group(6) or "").replace("p", ".").replace("P", ".")
            val = float(mag_raw)
            if sign.lower() in {"m", "n", "-"}:
                val = -val
            if not (-273.15 <= val <= 500.0):
                return None
            temp_c = val
            continue
        m_v_infix = _CORNER_VOLT_INFIX_RE.fullmatch(tok)
        m_v_p = _CORNER_VOLT_P_RE.fullmatch(tok)
        m_v_suf = _CORNER_VOLT_SUFFIX_RE.fullmatch(tok)
        m_v_pre = _CORNER_VOLT_PREFIX_RE.fullmatch(tok)
        if m_v_infix or m_v_p or m_v_suf or m_v_pre:
            if vdd_v is not None:
                return None
            if m_v_infix:
                val = float(f"{m_v_infix.group(1)}.{m_v_infix.group(2)}")
            elif m_v_p:
                val = float(f"{m_v_p.group(1)}.{m_v_p.group(2)}")
            elif m_v_suf:
                val = float(m_v_suf.group(1))
            else:
                val = float(m_v_pre.group(1))
            if not (0.0 < val <= 100.0):
                return None
            vdd_v = val
            continue
        if _CORNER_BARE_NUM_RE.fullmatch(tok):
            bare_nums.append(float(tok))
            continue
        return None

    if temp_c is None and len(bare_nums) == 1:
        candidate = bare_nums.pop()
        if -273.15 <= candidate <= 500.0:
            temp_c = candidate
    if bare_nums or process is None or temp_c is None or vdd_v is None:
        return None
    return (process, temp_c, vdd_v)


def _safe_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.+-]+", "_", value).strip("_") or "corner"


@dataclass(frozen=True)
class PVTCorner:
    """One point in a PVT matrix."""

    process_corner: str
    model_corner: str
    supply_v: float
    supply_scale: float
    temperature_c: float
    corner_id: str = field(init=False)

    def __post_init__(self) -> None:
        process = _normalise_process(self.process_corner)
        model = str(self.model_corner).strip()
        if not model:
            raise ValueError("model_corner must not be empty")
        supply = _finite_number(self.supply_v, "supply_v")
        scale = _finite_number(self.supply_scale, "supply_scale")
        temperature = _finite_number(self.temperature_c, "temperature_c")
        object.__setattr__(self, "process_corner", process)
        object.__setattr__(self, "model_corner", model)
        object.__setattr__(self, "supply_v", supply)
        object.__setattr__(self, "supply_scale", scale)
        object.__setattr__(self, "temperature_c", temperature)
        object.__setattr__(
            self,
            "corner_id",
            _safe_id(f"{process}_{model}_v{scale:g}_t{temperature:g}"),
        )

    @property
    def pvt_id(self) -> str:
        return self.corner_id

    @property
    def vdd(self) -> float:
        return self.supply_v

    @property
    def temperature(self) -> float:
        return self.temperature_c

    def to_dict(self) -> dict[str, Any]:
        return {
            "corner_id": self.corner_id,
            "pvt_id": self.corner_id,
            "process_corner": self.process_corner,
            "process": self.process_corner,
            "model_corner": self.model_corner,
            "model_section": self.model_corner,
            "supply_v": self.supply_v,
            "vdd_v": self.supply_v,
            "supply_scale": self.supply_scale,
            "temperature_c": self.temperature_c,
            "temperature": self.temperature_c,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]


def _lookup_mapping(mapping: Mapping[str, Any], key: str) -> Any:
    if key in mapping:
        return mapping[key]
    upper = key.upper()
    lower = key.lower()
    for candidate, value in mapping.items():
        if str(candidate).upper() == upper or str(candidate).lower() == lower:
            return value
    return None


def _resolve_profile(pdk: str = "generic", pdk_profile: Any | None = None) -> Any:
    """Load a normalized PDK profile for deck rendering."""
    if pdk_profile is not None:
        profile = pdk_profile
    else:
        if not pdk or not str(pdk).strip():
            raise ValueError(
                "A target PDK profile is required. Pass pdk=<your_pdk> or pdk_profile=... "
                "(copy configs/pdk/foundry_example.json.example to ~/.analog-copilot/pdk/<your_pdk>.json)."
            )
        from .pdk_profile import load_pdk_profile

        profile = load_pdk_profile(pdk)
    if hasattr(profile, "pdk_profile"):
        profile = getattr(profile, "pdk_profile") or getattr(profile, "pdk", pdk)
    if isinstance(profile, (str, Path)):
        from .pdk_profile import load_pdk_profile

        profile = load_pdk_profile(profile)
    elif not hasattr(profile, "spectre"):
        from .pdk_profile import PdkProfileV2

        profile = PdkProfileV2.from_dict(profile)
    return profile


def _corner_from_input(
    profile: Any,
    process_corner: str | PVTCorner | Mapping[str, Any] = "TT",
    *,
    temperature_c: float = 27.0,
    supply_v: float = 1.2,
    supply_scale: float | None = None,
) -> tuple[str, str, float, float]:
    """Normalize a PVT corner input and return process, model, VDD, temp."""
    if isinstance(process_corner, PVTCorner):
        return process_corner.process_corner, process_corner.model_corner, process_corner.supply_v, process_corner.temperature_c
    if isinstance(process_corner, Mapping):
        process = process_corner.get("process_corner", process_corner.get("process", "TT"))
        model = process_corner.get("model_corner", process_corner.get("model_section"))
        scale = process_corner.get("supply_scale", process_corner.get("voltage_scale", supply_scale if supply_scale is not None else 1.0))
        temp = process_corner.get("temperature_c", process_corner.get("temperature", temperature_c))
        process = _normalise_process(process)
        if model is None:
            from .pdk_profile import spectre_corner_sections

            model = spectre_corner_sections(profile, process.lower())[0]
        return process, str(model), _finite_number(supply_v, "supply_v") * _finite_number(scale, "supply_scale"), _finite_number(temp, "temperature_c")
    process = _normalise_process(process_corner)
    from .pdk_profile import spectre_corner_sections

    model = spectre_corner_sections(profile, process.lower())[0]
    scale = 1.0 if supply_scale is None else _finite_number(supply_scale, "supply_scale")
    return process, model, _finite_number(supply_v, "supply_v") * scale, _finite_number(temperature_c, "temperature_c")


def render_spectre_pvt_deck(
    profile: Any,
    process_corner: str | PVTCorner | Mapping[str, Any] = "TT",
    *,
    temperature_c: float = 27.0,
    supply_v: float = 1.2,
    supply_scale: float | None = None,
    body: str | Sequence[str] = (),
    analysis: str | Sequence[str] = "dcOp dc",
) -> str:
    """Render one self-contained Spectre 26.1 PVT deck.

    The model closure comes exclusively from the normalized profile, so every
    ``include ... section=...`` token is a section declared by that PDK.
    ``body`` is intentionally caller supplied to keep this helper independent
    of a schematic/netlist representation.
    """
    profile = _resolve_profile(getattr(profile, "pdk", "generic"), profile)
    process, model, vdd, temperature = _corner_from_input(
        profile, process_corner, temperature_c=temperature_c, supply_v=supply_v, supply_scale=supply_scale,
    )
    from .pdk_profile import render_spectre_includes

    includes = render_spectre_includes(profile, process.lower(), include_ahdl=False, as_lines=True)
    lines = [
        "simulator lang=spectre",
        *includes,
        f"parameters vdd={vdd:g}",
        f"simulatorOptions options temp={temperature:g}",
    ]
    if isinstance(body, str):
        if body.strip():
            lines.extend(body.rstrip().splitlines())
    else:
        lines.extend(str(item).rstrip("\n") for item in body)
    analyses = (analysis,) if isinstance(analysis, str) else tuple(analysis)
    lines.extend(str(item).rstrip("\n") for item in analyses if str(item).strip())
    return "\n".join(lines).rstrip() + "\n"


# Public spelling used by the v1.5 native verification contract.
render_pvt_spectre_deck = render_spectre_pvt_deck


def render_spectre_monte_carlo_deck(
    profile: Any,
    *,
    numruns: int = 100,
    variations: str = "all",
    process_corner: str | None = None,
    temperature_c: float = 27.0,
    supply_v: float = 1.2,
    supply_scale: float | None = None,
    body: str | Sequence[str] = (),
    analysis: str | Sequence[str] = "dcOp dc",
    seed: int = 12345,
    model_section: str | None = None,
) -> str:
    """Render a Spectre Monte Carlo deck with exact profile MC sections."""
    profile = _resolve_profile(getattr(profile, "pdk", "generic"), profile)
    if isinstance(numruns, bool) or int(numruns) != numruns or int(numruns) < 1:
        raise ValueError("numruns must be a positive integer")
    variations = str(variations).strip()
    if not variations or any(char.isspace() for char in variations):
        raise ValueError("variations must be a non-empty token")
    if isinstance(seed, bool) or int(seed) != seed:
        raise ValueError("seed must be an integer")
    if model_section is not None:
        model_section = str(model_section).strip()
        if not model_section or any(char.isspace() or char in '"\\' for char in model_section):
            raise ValueError("model_section must be a valid single section token")
    from .pdk_profile import render_spectre_includes

    includes = list(render_spectre_includes(profile, "mc", include_ahdl=False, as_lines=True))
    if model_section is not None:
        primary_model = profile.spectre.get("model_file")
        if primary_model:
            replaced = False
            updated: list[str] = []
            for line in includes:
                if not replaced and f'"{primary_model}"' in line and "section=" in line:
                    updated.append(f'include "{primary_model}" section={model_section}')
                    replaced = True
                else:
                    updated.append(line)
            if not replaced:
                updated.insert(0, f'include "{primary_model}" section={model_section}')
            includes = updated
    # Apply optional profile- or site-configured Monte Carlo include expansions
    # (e.g. expanding a wrapper MC section to its underlying stat + mc closure).
    expansions: list[Mapping[str, Any]] = []
    profile_exp = profile.spectre.get("mc_include_expansions") if isinstance(profile.spectre, Mapping) else None
    if isinstance(profile_exp, Mapping):
        expansions.append(profile_exp)
    elif isinstance(profile_exp, (list, tuple)):
        expansions.extend(item for item in profile_exp if isinstance(item, Mapping))
    try:
        from .settings import Settings
        site_exp_map = getattr(Settings.load(), "site_mc_include_expansions", None)
        if isinstance(site_exp_map, Mapping):
            pdk_entry = site_exp_map.get(getattr(profile, "pdk_id", ""))
            if isinstance(pdk_entry, Mapping):
                expansions.append(pdk_entry)
            elif isinstance(pdk_entry, (list, tuple)):
                expansions.extend(item for item in pdk_entry if isinstance(item, Mapping))
    except Exception:
        pass
    if expansions:
        expanded: list[str] = []
        for line in includes:
            matched = False
            for rule in expansions:
                match_sub = str(rule.get("match_substring", "")).strip()
                replacements = rule.get("replace_with")
                if match_sub and match_sub in line and isinstance(replacements, (list, tuple)) and replacements:
                    base_dir = line.split('"')[1].rsplit("/", 1)[0] if '"' in line else ""
                    for target in replacements:
                        path_part, _, sec_part = str(target).partition("::")
                        full_path = path_part if path_part.startswith("/") or not base_dir else f"{base_dir}/{path_part}"
                        sec_suffix = f" section={sec_part}" if sec_part else ""
                        expanded.append(f'include "{full_path}"{sec_suffix}')
                    matched = True
                    break
            if not matched:
                expanded.append(line)
        includes = expanded
    # Composite-parallel PDKs keep passive/BJT/diode/varactor nominal sections
    # beside their statistical MOS/resistor/MOM sections.  Skip nominal sections
    # already superseded by statistical blocks.
    if isinstance(profile.spectre, Mapping) and profile.spectre.get("include_style") == "composite_parallel":
        mc_replaced = ("section=tt", "section=res_tt", "section=mom_tt")
        for line in render_spectre_includes(profile, "tt", include_ahdl=False, as_lines=True):
            if line not in includes and not any(line.endswith(tok) for tok in mc_replaced):
                includes.append(line)
    lines = ["simulator lang=spectre", *includes]
    if process_corner is not None:
        process, _, vdd, temperature = _corner_from_input(
            profile, process_corner, temperature_c=temperature_c, supply_v=supply_v, supply_scale=supply_scale,
        )
        lines.extend([
            f"// nominal process corner {process}",
            f"parameters vdd={vdd:g}",
            f"simulatorOptions options temp={temperature:g}",
        ])
    else:
        scale = 1.0 if supply_scale is None else _finite_number(supply_scale, "supply_scale")
        lines.extend([
            f"parameters vdd={_finite_number(supply_v, 'supply_v') * scale:g}",
            f"simulatorOptions options temp={_finite_number(temperature_c, 'temperature_c'):g}",
        ])
    if isinstance(body, str):
        if body.strip():
            lines.extend(body.rstrip().splitlines())
    else:
        lines.extend(str(item).rstrip("\n") for item in body)
    lines.append(f"mc1 montecarlo variations={variations} numruns={int(numruns)} seed={int(seed)} savefamilyplots=yes {{")
    analyses = (analysis,) if isinstance(analysis, str) else tuple(analysis)
    lines.extend(str(item).rstrip("\n") for item in analyses if str(item).strip())
    lines.append("}")
    return "\n".join(lines).rstrip() + "\n"


def build_spectre_pvt_mc_decks(
    pdk: str = "",
    *,
    pdk_profile: Any | None = None,
    vdd: float | None = None,
    supply_scales: Sequence[float] = (1.0,),
    temperatures: Sequence[float] = (-40.0, 27.0, 125.0),
    process_corners: Sequence[str] = ("TT", "SS", "FF"),
    numruns: int = 100,
    variations: str = "all",
    body: str | Sequence[str] = (),
) -> dict[str, Any]:
    """Build the complete 3-process x 3-temperature PVT and MC deck set."""
    profile = _resolve_profile(pdk, pdk_profile)
    nominal_vdd = vdd
    if nominal_vdd is None:
        rails = profile.supply_rails
        nominal_vdd = next((float(item.get("nominal_v", 1.2)) for item in rails.values() if isinstance(item, Mapping)), 1.2)
    planner = PVTMatrixPlanner(
        process_corners=process_corners,
        vdd=nominal_vdd,
        supply_scales=supply_scales,
        temperatures=temperatures,
        pdk=pdk,
        pdk_profile=profile,
    )
    pvt = {
        corner.corner_id: render_spectre_pvt_deck(profile, corner, body=body)
        for corner in planner.plan()
    }
    mc = render_spectre_monte_carlo_deck(
        profile, numruns=numruns, variations=variations,
        supply_v=nominal_vdd, body=body,
    )
    return {
        "pdk": profile.pdk_id,
        "pvt": pvt,
        "pvt_decks": pvt,
        "monte_carlo": mc,
        "mc": mc,
        "mc_deck": mc,
        "planner": planner,
    }


generate_spectre_pvt_mc_decks = build_spectre_pvt_mc_decks
build_pvt_mc_decks = build_spectre_pvt_mc_decks


def _infer_nominal_vdd(
    voltages: Sequence[float],
    *,
    explicit_vdd: float | None = None,
    pdk_profile: Any | None = None,
) -> float:
    """Resolve nominal VDD for converting absolute ``supply_voltages`` to scales."""
    if explicit_vdd is not None:
        vdd = _finite_number(explicit_vdd, "vdd")
        if vdd <= 0:
            raise ValueError("vdd must be positive")
        return vdd
    rail_nominals: list[float] = []
    if pdk_profile is not None:
        rails = getattr(pdk_profile, "supply_rails", None)
        if isinstance(rails, Mapping):
            for item in rails.values():
                if isinstance(item, Mapping) and item.get("nominal_v") is not None:
                    try:
                        val = float(item["nominal_v"])
                        if math.isfinite(val) and val > 0:
                            rail_nominals.append(val)
                    except (TypeError, ValueError):
                        pass
    med = float(median(voltages))
    if len(voltages) >= 2:
        exact_rails = [
            nom for nom in rail_nominals
            if any(abs(v - nom) <= 1e-6 * max(1.0, nom) for v in voltages)
        ]
        if exact_rails:
            return min(exact_rails, key=lambda nom: abs(nom - med))
        return med
    single = float(voltages[0])
    if rail_nominals:
        closest = min(rail_nominals, key=lambda nom: abs(nom - single))
        if abs(closest - single) / closest <= 0.25:
            return closest
    return single


class PVTMatrixPlanner:
    """Generate and aggregate a deterministic PVT corner matrix.

    ``smart_prune`` retains the supply and temperature extremes for every
    process corner and keeps one nominal TT/27 C point as an anchor.  This is
    useful for a quick screening pass while retaining the points most likely
    to determine a specification margin.
    """

    def __init__(
        self,
        process_corners: Sequence[str] = _PROCESS_CORNERS,
        vdd: float | None = None,
        supply_scales: Sequence[float] | None = None,
        temperatures: Sequence[float] = (-40.0, 27.0, 125.0),
        pdk: str = "generic",
        corner_map: Mapping[str, str] | None = None,
        smart_prune: bool = False,
        pdk_profile: Any | None = None,
        execute_live: bool = False,
        ssh_host: str | None = None,
        netlist: Any | None = None,
        spectre_timeout: float = 180.0,
        supply_voltages: Sequence[float] | None = None,
        **kwargs: Any,
    ) -> None:
        # Accept names used by PDK profile files and earlier callers.
        if "vdd_nominal" in kwargs:
            vdd = kwargs.pop("vdd_nominal")
        if "supply_nominal" in kwargs:
            vdd = kwargs.pop("supply_nominal")
        if "voltage_scales" in kwargs:
            supply_scales = kwargs.pop("voltage_scales")
        if "temps" in kwargs:
            temperatures = kwargs.pop("temps")
        if "temperature_corners" in kwargs:
            temperatures = kwargs.pop("temperature_corners")
        if "extreme_prune" in kwargs:
            smart_prune = kwargs.pop("extreme_prune")
        if "smart_extreme" in kwargs:
            smart_prune = kwargs.pop("smart_extreme")
        if "pdk_corner_map" in kwargs:
            corner_map = kwargs.pop("pdk_corner_map")
        if "timeout_seconds" in kwargs:
            timeout_alias = kwargs.pop("timeout_seconds")
            if spectre_timeout == 180.0 and timeout_alias is not None:
                spectre_timeout = timeout_alias
        explicit_corners = kwargs.pop("corners", None)
        if explicit_corners is None and "corner_ids" in kwargs:
            explicit_corners = kwargs.pop("corner_ids")
        # Tolerate optional caller envelope / informational metadata cleanly.
        for _ignored in ("interaction_mode", "lib", "cell", "run_id"):
            kwargs.pop(_ignored, None)
        if kwargs:
            unknown = ", ".join(sorted(kwargs))
            raise TypeError(f"unexpected planner arguments: {unknown}")

        live_pdk = str(pdk).strip().lower()
        self.pdk = live_pdk or "generic"
        base_map = DEFAULT_CORNER_MAPS.get(self.pdk, DEFAULT_CORNER_MAPS["generic"])
        self.corner_map = dict(base_map)
        self.pdk_profile = pdk_profile
        if pdk_profile is None and self.pdk != "generic":
            try:
                from .pdk_profile import load_pdk_profile

                pdk_profile = load_pdk_profile(self.pdk)
                self.pdk_profile = pdk_profile
            except (FileNotFoundError, TypeError, ValueError):
                pdk_profile = None
        if pdk_profile is not None:
            profile = pdk_profile
            if isinstance(profile, (str, Path)):
                from .pdk_profile import load_pdk_profile

                profile = load_pdk_profile(profile)
                self.pdk_profile = profile
            elif not hasattr(profile, "spectre"):
                from .pdk_profile import PdkProfileV2

                profile = PdkProfileV2.from_dict(profile)
                self.pdk_profile = profile
            spectre = profile.spectre
            includes = spectre.get("corner_includes", {})
            aliases = spectre.get("corners", {})
            for process in _PROCESS_CORNERS:
                logical = process.lower()
                mapped = _lookup_mapping(aliases, logical)
                if mapped is None and _lookup_mapping(includes, logical) is not None:
                    mapped = logical
                if mapped is None:
                    composite = {"SF": "snfp", "FS": "fnsp"}.get(process)
                    if composite and _lookup_mapping(includes, composite) is not None:
                        mapped = composite
                if mapped is not None:
                    self.corner_map[process] = str(mapped)
            self.corner_specs = dict(includes)
        else:
            self.corner_specs = {}

        supply_explicit = supply_scales is not None or supply_voltages is not None
        parsed_voltages: tuple[float, ...] | None = None
        if supply_voltages is not None:
            if isinstance(supply_voltages, (str, bytes)) or not isinstance(supply_voltages, Iterable):
                raise ValueError("supply_voltages must be a non-empty sequence of positive numbers")
            converted: list[float] = []
            for item in supply_voltages:
                if isinstance(item, bool):
                    raise ValueError("supply_voltages entries must be positive numbers")
                val = _finite_si_number(item, "supply_voltage")
                if val <= 0:
                    raise ValueError("supply_voltages entries must be positive")
                converted.append(val)
            if not converted:
                raise ValueError("supply_voltages must not be empty")
            parsed_voltages = tuple(converted)

        if supply_scales is None:
            if parsed_voltages is not None:
                resolved_vdd = _infer_nominal_vdd(
                    parsed_voltages,
                    explicit_vdd=None if vdd is None else _finite_si_number(vdd, "vdd"),
                    pdk_profile=self.pdk_profile,
                )
                effective_scales: Sequence[float] = tuple(round(val / resolved_vdd, 6) for val in parsed_voltages)
            else:
                resolved_vdd = 1.2 if vdd is None else _finite_si_number(vdd, "vdd")
                effective_scales = (0.9, 1.0, 1.1)
        else:
            resolved_vdd = 1.2 if vdd is None else _finite_si_number(vdd, "vdd")
            effective_scales = supply_scales

        normalized_corners = tuple(_normalise_process(item) for item in process_corners)
        if execute_live and not supply_explicit and normalized_corners == _PROCESS_CORNERS and tuple(effective_scales) == (0.9, 1.0, 1.1):
            # Scenario 10's native smoke uses one nominal rail at each
            # temperature.  Offline planning keeps its historical 3-rail
            # matrix, while opt-in native execution avoids unnecessary runs.
            effective_scales = (1.0,)
            smoke_corners = (
                self.pdk_profile.spectre.get("live_smoke_corners")
                if self.pdk_profile is not None and isinstance(self.pdk_profile.spectre, Mapping)
                else None
            )
            if isinstance(smoke_corners, (list, tuple)) and smoke_corners:
                normalized_corners = tuple(_normalise_process(item) for item in smoke_corners)

        self.process_corners = normalized_corners
        if not self.process_corners:
            raise ValueError("process_corners must not be empty")
        self.vdd = _finite_si_number(resolved_vdd, "vdd")
        if self.vdd <= 0:
            raise ValueError("vdd must be positive")
        self.supply_scales = tuple(_finite_number(item, "supply_scale") for item in effective_scales)
        self.temperatures = tuple(_finite_si_number(item, "temperature") for item in temperatures)
        if not self.supply_scales or not self.temperatures:
            raise ValueError("supply_scales and temperatures must not be empty")
        self.execute_live = bool(execute_live)
        self.ssh_host = resolve_default_spectre_host(ssh_host)
        self.netlist = netlist
        self.spectre_timeout = _finite_number(spectre_timeout, "spectre_timeout")
        if corner_map:
            # A nested {pdk: {...}} map is convenient when loading a profile.
            selected = corner_map.get(self.pdk) if self.pdk in corner_map else None
            if isinstance(selected, Mapping):
                self.corner_map.update({str(k).upper(): str(v) for k, v in selected.items()})
            else:
                self.corner_map.update({str(k).upper(): str(v) for k, v in corner_map.items()})
        self.smart_prune = bool(smart_prune)
        self.corners: list[PVTCorner] = self._build_corners()
        self.results: dict[str, dict[str, Any]] = {}
        self._parsed_corners: dict[str, PVTCorner] = {}
        self._native_executed = False
        if explicit_corners is not None:
            if isinstance(explicit_corners, (str, bytes, Mapping)) or not isinstance(explicit_corners, Iterable):
                raise ValueError("corners must be a non-empty sequence of corner names or mappings")
            planned_subset: list[PVTCorner] = []
            seen_ids: set[str] = set()
            for raw_corner in explicit_corners:
                corner_obj = self._coerce_explicit_corner(raw_corner)
                if corner_obj.corner_id not in seen_ids:
                    seen_ids.add(corner_obj.corner_id)
                    planned_subset.append(corner_obj)
            if not planned_subset:
                raise ValueError("corners must not be empty")
            self.corners = planned_subset

    def map_process_corner(self, process_corner: str) -> str:
        canonical = _normalise_process(process_corner)
        mapped = _lookup_mapping(self.corner_map, canonical)
        if mapped is None:
            raise ValueError(f"no model corner mapping for {canonical}")
        return str(mapped)

    def _build_corners(self) -> list[PVTCorner]:
        scales = self.supply_scales
        temperatures = self.temperatures
        if self.smart_prune:
            scale_extremes = {min(scales), max(scales)}
            temp_extremes = {min(temperatures), max(temperatures)}
            scales = tuple(item for item in scales if item in scale_extremes)
            temperatures = tuple(item for item in temperatures if item in temp_extremes)

        corners = [
            PVTCorner(process, self.map_process_corner(process), self.vdd * scale, scale, temperature)
            for process in self.process_corners
            for scale in scales
            for temperature in temperatures
        ]
        if self.smart_prune and "TT" in self.process_corners and 1.0 in self.supply_scales and 27.0 in self.temperatures:
            # Keep one nominal anchor without re-introducing every interior
            # supply/temperature combination.
            nominal = PVTCorner("TT", self.map_process_corner("TT"), self.vdd, 1.0, 27.0)
            if nominal.corner_id not in {item.corner_id for item in corners}:
                corners.append(nominal)
        return corners

    def plan(self, *, smart_prune: bool | None = None) -> list[PVTCorner]:
        if smart_prune is not None and bool(smart_prune) != self.smart_prune:
            self.smart_prune = bool(smart_prune)
            self.corners = self._build_corners()
        return list(self.corners)

    generate = plan

    def render_spectre_deck(self, corner: PVTCorner | Mapping[str, Any] | str = "TT", *,
                            body: str | Sequence[str] = (),
                            analysis: str | Sequence[str] = "dcOp dc") -> str:
        """Render one planned corner as a valid Spectre deck."""
        profile = self.pdk_profile or self.pdk
        if isinstance(corner, str):
            try:
                resolved_id = self._corner_id(corner)
                found = next((item for item in self.corners if item.corner_id == resolved_id), None)
                if found is None:
                    found = self._parsed_corners.get(resolved_id)
                if found is not None:
                    corner = found
            except (KeyError, ValueError):
                pass
        return render_spectre_pvt_deck(profile, corner, body=body, analysis=analysis)

    def render_monte_carlo_deck(self, *, numruns: int = 100, variations: str = "all",
                                body: str | Sequence[str] = (),
                                analysis: str | Sequence[str] = "dcOp dc") -> str:
        """Render the profile's exact MC model closure and analysis."""
        return render_spectre_monte_carlo_deck(
            self.pdk_profile or self.pdk, numruns=numruns, variations=variations,
            supply_v=self.vdd, body=body, analysis=analysis,
        )

    def _parse_engineer_corner(self, text: str) -> PVTCorner | None:
        parsed = parse_pvt_corner_name(text)
        if parsed is None:
            return None
        proc_lower, temp_c, vdd_v = parsed
        proc_upper = proc_lower.upper()
        for item in self.corners:
            if (
                item.process_corner == proc_upper
                and math.isclose(item.temperature_c, temp_c, abs_tol=1e-3)
                and math.isclose(item.supply_v, vdd_v, rel_tol=1e-3, abs_tol=1e-3)
            ):
                return item
        model = self.map_process_corner(proc_upper)
        scale = round(vdd_v / self.vdd, 6)
        return PVTCorner(proc_upper, model, vdd_v, scale, temp_c)

    def _resolve_corner_str(self, text: str) -> str | None:
        cleaned = text.strip()
        if not cleaned:
            return None
        for item in self.corners:
            if item.corner_id == cleaned:
                return item.corner_id
        folded = cleaned.casefold()
        for item in self.corners:
            if item.corner_id.casefold() == folded:
                return item.corner_id
        try:
            proc = _normalise_process(cleaned)
        except ValueError:
            proc = None
        if proc is not None:
            matches = [item for item in self.corners if item.process_corner == proc]
            if len(matches) == 1:
                return matches[0].corner_id
            if len(matches) > 1:
                return min(
                    matches,
                    key=lambda item: (abs(item.supply_scale - 1.0), abs(item.temperature_c - 27.0)),
                ).corner_id
        model_matches = [item for item in self.corners if item.model_corner.casefold() == folded]
        if len(model_matches) == 1:
            return model_matches[0].corner_id
        if len(model_matches) > 1:
            return min(
                model_matches,
                key=lambda item: (abs(item.supply_scale - 1.0), abs(item.temperature_c - 27.0)),
            ).corner_id
        parsed_corner = self._parse_engineer_corner(cleaned)
        if parsed_corner is not None:
            self._parsed_corners[parsed_corner.corner_id] = parsed_corner
            return parsed_corner.corner_id
        return None

    def _coerce_explicit_corner(self, corner: PVTCorner | Mapping[str, Any] | str) -> PVTCorner:
        if isinstance(corner, PVTCorner):
            return corner
        if isinstance(corner, Mapping):
            raw_proc = corner.get("process_corner", corner.get("process"))
            raw_supply = corner.get("supply_v", corner.get("vdd"))
            raw_scale = corner.get("supply_scale", corner.get("voltage_scale"))
            raw_temp = corner.get("temperature_c", corner.get("temperature"))
            if raw_proc is not None and (raw_supply is not None or raw_scale is not None or raw_temp is not None):
                process = _normalise_process(raw_proc)
                model = str(corner.get("model_corner", corner.get("section", corner.get("model_section", self.map_process_corner(process)))))
                if raw_supply is not None:
                    supply_v = _finite_si_number(raw_supply, "supply_v")
                    if supply_v <= 0:
                        raise ValueError("supply_v must be positive")
                    scale = round(supply_v / self.vdd, 6)
                else:
                    scale = _finite_si_number(raw_scale if raw_scale is not None else 1.0, "supply_scale")
                    supply_v = self.vdd * scale
                temp_c = _finite_si_number(raw_temp if raw_temp is not None else 27.0, "temperature")
                built = PVTCorner(process, model, supply_v, scale, temp_c)
                alias_name = corner.get("corner_id", corner.get("pvt_id", corner.get("id", corner.get("name"))))
                if alias_name:
                    self._parsed_corners[str(alias_name).strip()] = built
                return built
            alias_name = corner.get("corner_id", corner.get("pvt_id", corner.get("id", corner.get("name"))))
            if alias_name:
                cid = self._corner_id(str(alias_name))
                found = next((item for item in self.corners if item.corner_id == cid), None) or self._parsed_corners.get(cid)
                if found is not None:
                    return found
        cid = self._corner_id(corner)
        found = next((item for item in self.corners if item.corner_id == cid), None) or self._parsed_corners.get(cid)
        if found is None:
            raise ValueError(f"Could not resolve explicit PVT corner {corner!r}")
        return found

    def _corner_id(self, corner: PVTCorner | Mapping[str, Any] | str) -> str:
        if isinstance(corner, PVTCorner):
            return corner.corner_id
        if isinstance(corner, Mapping):
            value = corner.get("corner_id", corner.get("pvt_id", corner.get("id", corner.get("name"))))
            if value:
                resolved = self._resolve_corner_str(str(value))
                if resolved is not None:
                    return resolved
            if any(k in corner for k in ("process_corner", "process", "supply_v", "vdd", "supply_scale", "voltage_scale", "temperature_c", "temperature")):
                built = self._coerce_explicit_corner(corner)
                self._parsed_corners[built.corner_id] = built
                return built.corner_id
            if value:
                return str(value)
            process = _normalise_process(corner.get("process_corner", corner.get("process", "TT")))
            model = corner.get("model_corner", corner.get("model_section", self.map_process_corner(process)))
            scale = corner.get("supply_scale", corner.get("voltage_scale", 1.0))
            temperature = corner.get("temperature_c", corner.get("temperature", 27.0))
            return PVTCorner(process, model, self.vdd * float(scale), float(scale), float(temperature)).corner_id
        resolved = self._resolve_corner_str(str(corner))
        if resolved is not None:
            return resolved
        valid_ids = [item.corner_id for item in self.corners]
        preview = ", ".join(valid_ids[:8]) + (f", ... ({len(valid_ids)} total)" if len(valid_ids) > 8 else "")
        raise ValueError(
            f"Unknown PVT corner {corner!r}. "
            f"Valid predefined corner_ids: [{preview}]. "
            "Accepted <PROC>_<TEMP>C_<VDD>V engineer formats include "
            "'FF_125C_0p81V', 'TT_m40C_0p81V', 'SS_-40C_0.81V', 'SF_27C_0p90V', 'top_ff_125C_1v08', 'tt_25c_1p8v'."
        )

    @staticmethod
    def _extract_metrics(result: Any, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if isinstance(result, Mapping):
            metrics = result.get("metrics", result.get("measurements", result))
            values = dict(metrics) if isinstance(metrics, Mapping) else {}
            if extra:
                values.update(extra)
            return values
        return dict(extra or {}) | {"value": result}

    def record_result(
        self,
        corner: PVTCorner | Mapping[str, Any] | str,
        result: Mapping[str, Any] | Any,
        **metrics: Any,
    ) -> dict[str, Any]:
        corner_id = self._corner_id(corner)
        corner_obj = next((item for item in self.corners if item.corner_id == corner_id), None)
        if corner_obj is None:
            corner_obj = self._parsed_corners.get(corner_id)
        entry = {
            "corner": corner_obj.to_dict() if corner_obj else (dict(corner) if isinstance(corner, Mapping) else {"corner_id": corner_id}),
            "metrics": self._extract_metrics(result, metrics),
        }
        if isinstance(result, Mapping):
            for key in (
                "status", "verification_status", "ok", "error", "run_id", "source",
                "evidence_level", "spectre_version", "log_summary", "remote_dir",
            ):
                if key in result:
                    entry[key] = result[key]
        self.results[corner_id] = entry
        return entry

    add_result = record_result

    def record_results(self, results: Mapping[Any, Any] | Iterable[Mapping[str, Any]]) -> None:
        if isinstance(results, Mapping):
            for corner, result in results.items():
                self.record_result(corner, result)
            return
        for item in results:
            if not isinstance(item, Mapping):
                raise ValueError("iterable PVT results must contain mappings")
            corner = item.get("corner", item.get("corner_id", item.get("pvt_id")))
            if corner is None:
                raise ValueError("PVT result is missing corner/corner_id")
            self.record_result(corner, item)

    @staticmethod
    def _pvt_metrics(documents: Sequence[tuple[str, str]], vdd: float) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        dcop_idd_ua: float | None = None
        for doc_name, document in documents:
            parsed = _parse_psf_ascii(document)
            if str(doc_name).strip().lower().startswith("dcop"):
                dcop_raw = _find_signal(parsed, "idd", "I(VDD)", "i(vdd)", "VDD:p", "I(V0)", "V0:p")
                if isinstance(dcop_raw, (int, float)) and not isinstance(dcop_raw, bool) and math.isfinite(float(dcop_raw)):
                    dcop_idd_ua = abs(float(dcop_raw)) * 1e6
            for key, value in parsed.items():
                if key not in merged:
                    merged[key] = value
                elif isinstance(value, list) and isinstance(merged[key], list):
                    merged[key].extend(value)
        vin = _find_signal(merged, "vin", "vin_bias", "V(vin)")
        vout = _find_signal(merged, "vout", "out", "V(out)")
        idd = _find_signal(merged, "idd", "I(VDD)", "i(vdd)", "VDD:p", "I(V0)", "V0:p")
        def values(value: Any) -> list[float]:
            if isinstance(value, (list, tuple)):
                return [float(item) for item in value if isinstance(item, (int, float)) and math.isfinite(float(item))]
            return [float(value)] if isinstance(value, (int, float)) and math.isfinite(float(value)) else []
        vin_values = values(vin)
        vout_values = values(vout)
        idd_values = values(idd)
        metrics: dict[str, Any] = {}
        if vout_values:
            if vin_values and len(vin_values) == len(vout_values):
                target = vdd / 2.0
                index = min(range(len(vin_values)), key=lambda item: abs(vin_values[item] - target))
                metrics["vout_v"] = vout_values[index]
                if len(vin_values) > 1:
                    slopes = []
                    for left, right in zip(range(len(vin_values) - 1), range(1, len(vin_values))):
                        delta = vin_values[right] - vin_values[left]
                        if delta:
                            slopes.append((vout_values[right] - vout_values[left]) / delta)
                    if slopes:
                        metrics["gain"] = max(abs(item) for item in slopes)
            else:
                metrics["vout_v"] = vout_values[-1]
        if dcop_idd_ua is not None:
            metrics["idd_ua"] = dcop_idd_ua
        elif idd_values:
            metrics["idd_ua"] = abs(idd_values[-1]) * 1e6
        # A scalar print result is useful for custom benches that name their
        # measurement directly rather than saving V(out)/I(VDD).
        for name in ("gain", "idd_ua", "vout_v"):
            candidate = _find_signal(merged, name)
            if candidate is not None and name not in metrics:
                scalar = values(candidate)
                if scalar:
                    metrics[name] = scalar[-1]
        return metrics

    def run_live(self, *, netlist: Any | None = None, specs: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Run every planned PVT point through the native Spectre bridge."""
        profile = _resolve_profile(self.pdk, self.pdk_profile)
        supplied_netlist = self.netlist if netlist is None else netlist
        body_override = _coerce_netlist(supplied_netlist)
        for corner in self.corners:
            body = body_override if body_override is not None else _pvt_default_body(self.pdk, corner.supply_v)
            deck = render_spectre_pvt_deck(profile, corner, body=body, analysis="dcOp dc")
            bridge = _remote_spectre_run(
                deck,
                kind="pvt",
                ssh_host=self.ssh_host,
                timeout=self.spectre_timeout,
            )
            documents = _native_documents(bridge)
            combined_log = "\n".join((bridge.get("stdout", ""), bridge.get("stderr", "")))
            metrics = self._pvt_metrics(documents, corner.supply_v)
            result = {
                "metrics": metrics,
                "status": "passed" if bridge.get("status") == "passed" and metrics else "failed",
                "verification_status": "passed" if bridge.get("status") == "passed" and metrics else "failed",
                "evidence_level": "native_spectre",
                "spectre_version": _native_version(combined_log),
                "log_summary": _native_log_summary(combined_log),
                "remote_dir": bridge.get("remote_dir"),
                "error": "; ".join(bridge.get("errors", [])) if bridge.get("errors") else None,
            }
            self.record_result(corner, result)
        self._native_executed = True
        return self.aggregate(specs)

    run = run_live

    def _rows(self) -> list[dict[str, Any]]:
        rows = []
        for corner in self.corners:
            entry = self.results.get(corner.corner_id)
            rows.append({"corner": corner.to_dict(), "metrics": dict(entry.get("metrics", {})) if entry else {}, "recorded": bool(entry)})
        # Preserve explicitly recorded custom corners after planned corners.
        for corner_id, entry in self.results.items():
            if not any(row["corner"].get("corner_id") == corner_id for row in rows):
                rows.append({"corner": entry.get("corner", {"corner_id": corner_id}), "metrics": dict(entry.get("metrics", {})), "recorded": True})
        return rows

    @staticmethod
    def _spec_limits(spec: Any) -> tuple[float | None, float | None, float | None]:
        if isinstance(spec, Mapping):
            lower = next((spec[key] for key in ("min", "minimum", "lsl", "lower", "lower_limit") if key in spec), None)
            upper = next((spec[key] for key in ("max", "maximum", "usl", "upper", "upper_limit") if key in spec), None)
            target = spec.get("target", spec.get("nominal"))
        elif isinstance(spec, (tuple, list)) and len(spec) == 2:
            lower, upper, target = spec[0], spec[1], None
        else:
            lower = upper = None
            target = spec
        return (
            _finite_si_number(lower, "spec lower") if lower is not None else None,
            _finite_si_number(upper, "spec upper") if upper is not None else None,
            _finite_si_number(target, "spec target") if target is not None else None,
        )

    def aggregate(
        self,
        specs: Mapping[str, Any] | None = None,
        results: Mapping[Any, Any] | Iterable[Mapping[str, Any]] | None = None,
        *,
        required_corners: Sequence[PVTCorner | Mapping[str, Any] | str] | None = None,
        execute_live: bool | None = None,
        ssh_host: str | None = None,
        netlist: Any | None = None,
    ) -> dict[str, Any]:
        if results is not None:
            self.record_results(results)
        if ssh_host is not None:
            self.ssh_host = str(ssh_host)
        live = self.execute_live if execute_live is None else bool(execute_live)
        if live and not self._native_executed:
            self.execute_live = True
            return self.run_live(netlist=netlist, specs=specs)
        rows = self._rows()
        has_explicit_specs = isinstance(specs, Mapping) and bool(specs)
        if specs is None:
            metric_names = sorted({str(key) for row in rows for key in row["metrics"]})
            effective_specs: Mapping[str, Any] = {name: None for name in metric_names}
        else:
            effective_specs = specs
        required_ids = {corner.corner_id for corner in self.corners}
        for corner in required_corners or ():
            try:
                required_ids.add(self._corner_id(corner))
            except (KeyError, ValueError):
                required_ids.add(str(corner))
        row_ids = {str(row["corner"].get("corner_id", row["corner"].get("id"))) for row in rows}
        recorded_ids = {
            str(row["corner"].get("corner_id", row["corner"].get("id")))
            for row in rows
            if row.get("recorded")
        }
        missing_required = sorted(required_ids - recorded_ids)
        spec_summary: dict[str, Any] = {}
        degraded_metrics: list[str] = []
        failed_metrics: list[str] = []
        worst_failed_corners: list[str] = []
        for metric, spec in effective_specs.items():
            lower, upper, target = self._spec_limits(spec)
            has_constraint = any(bound is not None for bound in (lower, upper, target))
            values: list[tuple[dict[str, Any], float]] = []
            missing_corners = list(sorted(required_ids - row_ids))
            invalid_corners: list[str] = []
            for row in rows:
                corner_id = str(row["corner"].get("corner_id", row["corner"].get("id")))
                if metric in row["metrics"]:
                    value = row["metrics"].get(metric)
                    parsed_val = _parse_si_value(value)
                    if parsed_val is not None:
                        values.append((row, parsed_val))
                    else:
                        invalid_corners.append(corner_id)
                elif corner_id in required_ids:
                    missing_corners.append(corner_id)
            missing_corners = sorted(set(missing_corners))
            invalid_corners = sorted(set(invalid_corners))
            if not has_constraint:
                spec_summary[str(metric)] = {
                    "spec": spec,
                    "lower": lower,
                    "upper": upper,
                    "target": target,
                    "min_observed": min(value for _, value in values) if values else None,
                    "max_observed": max(value for _, value in values) if values else None,
                    "worst_case_corner": None,
                    "worst_case_value": None,
                    "margin": None,
                    "passed_corners": 0,
                    "evaluated_corners": len(values),
                    "invalid_corners": invalid_corners,
                    "status": "not_evaluated",
                    "missing_corners": missing_corners,
                }
                continue
            if not values:
                metric_status = "failed" if invalid_corners else "not_evaluated"
                if metric_status == "failed":
                    failed_metrics.append(str(metric))
                    worst_failed_corners.extend(invalid_corners)
                spec_summary[str(metric)] = {
                    "spec": spec,
                    "lower": lower,
                    "upper": upper,
                    "target": target,
                    "status": metric_status,
                    "worst_case_corner": invalid_corners[0] if invalid_corners else None,
                    "worst_case_value": None,
                    "margin": None,
                    "passed_corners": 0,
                    "evaluated_corners": 0,
                    "invalid_corners": invalid_corners,
                    "missing_corners": missing_corners,
                }
                continue

            def margin(value: float) -> float:
                margins = []
                if lower is not None:
                    margins.append(value - lower)
                if upper is not None:
                    margins.append(upper - value)
                if target is not None and not margins:
                    margins.append(-abs(value - target))
                return min(margins)

            worst_row, worst_value = min(values, key=lambda pair: margin(pair[1]))
            worst_margin = margin(worst_value)
            worst_corner_id = worst_row["corner"].get("corner_id", worst_row["corner"].get("id"))
            pass_count = sum(margin(value) >= 0 for _, value in values)
            min_obs = min(value for _, value in values)
            max_obs = max(value for _, value in values)
            if invalid_corners or pass_count < len(values):
                metric_status = "failed"
                failed_metrics.append(str(metric))
                if worst_corner_id:
                    worst_failed_corners.append(str(worst_corner_id))
                worst_failed_corners.extend(invalid_corners)
            elif missing_corners:
                metric_status = "partial"
            else:
                metric_status = "passed"
                ref_scale = max((abs(b) for b in (lower, upper, target) if b is not None), default=1.0) or 1.0
                if worst_margin <= 0.05 * ref_scale or (max_obs > 0 and min_obs >= 0 and (max_obs - min_obs) > 0.25 * max_obs):
                    degraded_metrics.append(str(metric))
            spec_summary[str(metric)] = {
                "spec": spec,
                "lower": lower,
                "upper": upper,
                "target": target,
                "min_observed": min_obs,
                "max_observed": max_obs,
                "worst_case_corner": worst_corner_id,
                "worst_case_value": worst_value,
                "margin": worst_margin,
                "passed_corners": pass_count,
                "evaluated_corners": len(values),
                "invalid_corners": invalid_corners,
                "status": metric_status,
                "missing_corners": missing_corners,
            }
        failed_execution_corners = sorted(
            cid for cid, entry in self.results.items()
            if str(entry.get("verification_status", entry.get("status", ""))).strip().lower() in {"failed", "error"}
            or entry.get("ok") is False
            or bool(entry.get("error"))
        )
        statuses = [item["status"] for item in spec_summary.values()]
        constrained_statuses = [
            item["status"] for item in spec_summary.values()
            if any(item.get(bound) is not None for bound in ("lower", "upper", "target"))
        ]
        recorded_corners = sum(row["recorded"] for row in rows)
        if failed_execution_corners or "failed" in statuses:
            status = "failed"
        elif recorded_corners == 0 or not has_explicit_specs or not constrained_statuses or all(item == "not_evaluated" for item in constrained_statuses):
            status = "not_evaluated"
        elif missing_required or any(item in {"partial", "not_evaluated"} for item in constrained_statuses):
            status = "partial"
        else:
            status = "passed"
        evidence_levels = {str(entry.get("evidence_level")) for entry in self.results.values() if entry.get("evidence_level")}
        evidence_level = "native_spectre" if evidence_levels == {"native_spectre"} and len(self.results) == len(self.corners) else (
            "behavioral" if evidence_levels else "synthetic"
        )
        diagnostic_hints: list[dict[str, Any]] = []
        if status == "failed":
            offending_corners = sorted(set(worst_failed_corners) | set(failed_execution_corners))
            diagnostic_hints.append({
                "code": "pvt_corner_violation",
                "severity": "error",
                "recommended_skill": "pvt-corner-closure",
                "message": (
                    f"PVT verification failed on metrics {failed_metrics or ['execution']} "
                    f"(worst/failed corners: {', '.join(offending_corners[:6]) or 'unknown'})."
                ),
                "failed_metrics": failed_metrics,
                "failed_corners": offending_corners,
            })
        elif degraded_metrics:
            diagnostic_hints.append({
                "code": "pvt_corner_degradation",
                "severity": "warning",
                "recommended_skill": "pvt-corner-closure",
                "message": f"PVT margin/corner degradation observed on {', '.join(degraded_metrics)}.",
                "degraded_metrics": degraded_metrics,
            })
        elif status == "partial" and missing_required:
            diagnostic_hints.append({
                "code": "pvt_partial_coverage",
                "severity": "warning",
                "recommended_skill": "pvt-corner-closure",
                "message": f"PVT matrix is partially evaluated ({len(missing_required)} required corners missing).",
                "missing_corners": missing_required,
            })
        summary = {
            "status": status,
            "verification_status": status,
            "evidence_level": evidence_level,
            "pdk": self.pdk,
            "smart_prune": self.smart_prune,
            "planned_corners": len(self.corners),
            "required_corners": len(required_ids),
            "recorded_corners": recorded_corners,
            "missing_corners": missing_required,
            "failed_execution_corners": failed_execution_corners,
            "corners": [row["corner"] | {"metrics": row["metrics"], "recorded": row["recorded"]} for row in rows],
            "specs": spec_summary,
        }
        if diagnostic_hints:
            summary["diagnostic_hints"] = diagnostic_hints
            summary["recommended_skill"] = "pvt-corner-closure"
        summary["spectre_versions"] = sorted({str(entry["spectre_version"]) for entry in self.results.values() if entry.get("spectre_version")})
        summary["log_summaries"] = [str(entry["log_summary"]) for entry in self.results.values() if entry.get("log_summary")]
        summary["spectre_version"] = summary["spectre_versions"][0] if len(summary["spectre_versions"]) == 1 else summary["spectre_versions"]
        summary["spectre_log_summary"] = " | ".join(summary["log_summaries"])
        summary["markdown"] = pvt_summary_markdown(summary)
        return summary

    aggregate_results = aggregate

    def to_json(self, specs: Mapping[str, Any] | None = None, *, indent: int | None = 2) -> str:
        return json.dumps(self.aggregate(specs), indent=indent, sort_keys=True, allow_nan=False)

    def to_markdown(self, specs: Mapping[str, Any] | None = None) -> str:
        return self.aggregate(specs)["markdown"]


def _format_number(value: Any, digits: int = 6) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and not math.isfinite(value):
        return "—"
    if isinstance(value, (int, float)):
        return f"{value:.{digits}g}"
    return str(value)


def pvt_summary_markdown(summary: Mapping[str, Any]) -> str:
    lines = [
        "## PVT corner summary",
        "",
        f"Status: **{summary.get('status', 'not_evaluated')}**  ",
        f"evidence_level: {summary.get('evidence_level', 'synthetic')}  ",
        f"Planned corners: {summary.get('planned_corners', 0)}  ",
        f"Recorded corners: {summary.get('recorded_corners', 0)}",
        "",
        "| Process | Model section | VDD (V) | Temperature (°C) | Recorded | Metrics |",
        "| --- | --- | ---: | ---: | :---: | --- |",
    ]
    for row in summary.get("corners", []):
        metrics = ", ".join(f"{key}={_format_number(value)}" for key, value in row.get("metrics", {}).items()) or "—"
        lines.append(
            f"| {row.get('process_corner', row.get('process', '—'))} | {row.get('model_corner', row.get('model_section', '—'))} | "
            f"{_format_number(row.get('supply_v'))} | {_format_number(row.get('temperature_c', row.get('temperature')))} | "
            f"{'yes' if row.get('recorded') else 'no'} | {metrics} |"
        )
    if summary.get("specs"):
        lines.extend(["", "### Specification margins", "", "| Metric | Worst corner | Worst value | Margin | Status |", "| --- | --- | ---: | ---: | --- |"])
        for metric, item in summary["specs"].items():
            lines.append(
                f"| {metric} | {item.get('worst_case_corner') or '—'} | {_format_number(item.get('worst_case_value'))} | "
                f"{_format_number(item.get('margin'))} | {item.get('status', 'not_evaluated')} |"
            )
    return "\n".join(lines) + "\n"


def generate_pvt_matrix(**kwargs: Any) -> list[dict[str, Any]]:
    """Functional convenience wrapper returning serialisable corner records."""

    return [corner.to_dict() for corner in PVTMatrixPlanner(**kwargs).plan()]


def aggregate_pvt_results(
    results: Mapping[Any, Any] | Iterable[Mapping[str, Any]],
    specs: Mapping[str, Any] | None = None,
    **planner_kwargs: Any,
) -> dict[str, Any]:
    required_corners = planner_kwargs.pop("required_corners", None)
    planner = PVTMatrixPlanner(**planner_kwargs)
    return planner.aggregate(specs, results, required_corners=required_corners)


def plan_pvt_matrix(*args: Any, execute_live: bool = False, ssh_host: str | None = None, **kwargs: Any) -> dict[str, Any]:
    """Plan a PVT matrix and optionally execute native Spectre points."""
    if args:
        if len(args) != 1 or not isinstance(args[0], Mapping):
            raise TypeError("plan_pvt_matrix accepts at most one mapping argument")
        kwargs = {**dict(args[0]), **kwargs}
        execute_live = bool(kwargs.pop("execute_live", execute_live))
        ssh_host = kwargs.pop("ssh_host", ssh_host)
    corner_results = kwargs.pop("corner_results", None)
    supplied_results = kwargs.pop("results", None)
    if supplied_results is None:
        supplied_results = corner_results
    specs = kwargs.pop("specs", None)
    planner = PVTMatrixPlanner(execute_live=execute_live, ssh_host=ssh_host, **kwargs)
    if supplied_results is not None:
        planner.record_results(supplied_results)
    summary = planner.aggregate(specs, execute_live=execute_live)
    return {
        **summary,
        "matrix": [corner.to_dict() for corner in planner.plan()],
        "summary": summary,
    }


def run_pvt_matrix(*args: Any, execute_live: bool = False, ssh_host: str | None = None, **kwargs: Any) -> dict[str, Any]:
    """Execute and aggregate PVT, preserving the planner for callers."""
    if args:
        if len(args) != 1 or not isinstance(args[0], Mapping):
            raise TypeError("run_pvt_matrix accepts at most one mapping argument")
        kwargs = {**dict(args[0]), **kwargs}
        execute_live = bool(kwargs.pop("execute_live", execute_live))
        ssh_host = kwargs.pop("ssh_host", ssh_host)
    corner_results = kwargs.pop("corner_results", None)
    supplied_results = kwargs.pop("results", None)
    if supplied_results is None:
        supplied_results = corner_results
    specs = kwargs.pop("specs", None)
    planner = PVTMatrixPlanner(execute_live=execute_live, ssh_host=ssh_host, **kwargs)
    if supplied_results is not None:
        planner.record_results(supplied_results)
    summary = planner.run_live(specs=specs) if execute_live else planner.aggregate(specs)
    return {**summary, "matrix": [corner.to_dict() for corner in planner.plan()], "summary": summary}


def evaluate_pvt(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return run_pvt_matrix(*args, **kwargs)


def verification_pvt(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return run_pvt_matrix(*args, **kwargs)


@dataclass(frozen=True)
class MonteCarloResult:
    metric: str
    count: int
    mean: float
    std: float
    minimum: float
    maximum: float
    quantiles: dict[str, float]
    cp: float | None
    cpk: float | None
    projected_yield_3sigma: float
    projected_yield_6sigma: float
    spec_yield: float | None
    outliers: list[dict[str, Any]]
    passed: bool | None
    yield_pass: bool | None
    cpk_pass: bool | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]


def _json_safe_raw(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _coerce_mc_sample(value: Any) -> tuple[float | None, str | None]:
    if value is None:
        return None, "missing_value"
    if isinstance(value, bool):
        return None, "boolean_not_numeric"
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            return None, "non_finite_value"
        return number, None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, "empty_string"
        lowered = text.lower()
        if (
            "eval" in lowered
            or "err" in lowered
            or lowered in {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "-infinity", "null", "none", "n/a", "na"}
        ):
            return None, f"invalid_token:{text}"
        try:
            number = float(text)
        except ValueError:
            return None, f"non_numeric:{text}"
        if not math.isfinite(number):
            return None, "non_finite_value"
        return number, None
    return None, f"unsupported_type:{type(value).__name__}"


def _read_samples_detailed(source: Any) -> tuple[list[float], list[Any], list[dict[str, Any]]]:
    if isinstance(source, (str, Path)):
        path = Path(source)
        if not path.exists():
            raise FileNotFoundError(path)
        if path.suffix.lower() == ".csv":
            with path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            values: list[float] = []
            labels: list[Any] = []
            failed: list[dict[str, Any]] = []
            for index, row in enumerate(rows):
                candidate = next((value for key, value in row.items() if str(key).lower() in {"value", "sample", "measurement", "metric"}), None)
                if candidate is None:
                    candidate = next(iter(row.values()), None)
                label = row.get("run_id", row.get("id", index))
                parsed, reason = _coerce_mc_sample(candidate)
                if parsed is not None:
                    values.append(parsed)
                    labels.append(label)
                else:
                    failed.append({"index": index, "run_id": label, "raw_value": _json_safe_raw(candidate), "reason": reason})
            return values, labels, failed
        payload = json.loads(path.read_text(encoding="utf-8"))
        return _read_samples_detailed(payload)
    if isinstance(source, Mapping):
        if "samples" in source:
            return _read_samples_detailed(source["samples"])
        values = []
        labels = []
        failed = []
        for index, (key, value) in enumerate(source.items()):
            if isinstance(value, Mapping):
                value = value.get("value", value.get("sample", value.get("measurement")))
            parsed, reason = _coerce_mc_sample(value)
            if parsed is not None:
                values.append(parsed)
                labels.append(key)
            else:
                failed.append({"index": index, "run_id": key, "raw_value": _json_safe_raw(value), "reason": reason})
        return values, labels, failed
    if isinstance(source, Sequence) and not isinstance(source, (str, bytes, bytearray)):
        values = []
        labels = []
        failed = []
        for index, item in enumerate(source):
            label: Any = index
            if isinstance(item, Mapping):
                label = item.get("run_id", item.get("id", index))
                item = item.get("value", item.get("sample", item.get("measurement")))
            parsed, reason = _coerce_mc_sample(item)
            if parsed is not None:
                values.append(parsed)
                labels.append(label)
            else:
                failed.append({"index": index, "run_id": label, "raw_value": _json_safe_raw(item), "reason": reason})
        return values, labels, failed
    raise TypeError("MC samples must be a sequence, mapping, JSON/CSV path, or receipt")


def _read_samples(source: Any) -> tuple[list[float], list[Any]]:
    values, labels, failed = _read_samples_detailed(source)
    if failed:
        raise ValueError(f"MC sample invalid: {failed[0]['reason']}")
    return values, labels


def _quantile(sorted_values: Sequence[float], probability: float) -> float:
    if not sorted_values:
        raise ValueError("quantile requires samples")
    position = (len(sorted_values) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(sorted_values[lower])
    fraction = position - lower
    return float(sorted_values[lower] + fraction * (sorted_values[upper] - sorted_values[lower]))


def _cdf(value: float, mean: float, std: float) -> float:
    if std <= 0:
        return 1.0 if value >= mean else 0.0
    return 0.5 * (1.0 + math.erf((value - mean) / (std * math.sqrt(2.0))))


class MonteCarloAnalyzer:
    """Compute distribution statistics and simple capability gates."""

    def __init__(self, min_samples: int = 30, max_samples: int = 1000) -> None:
        if min_samples < 1 or max_samples < min_samples:
            raise ValueError("invalid Monte Carlo sample limits")
        self.min_samples = int(min_samples)
        self.max_samples = int(max_samples)

    def analyze(
        self,
        samples: Any = None,
        *,
        metric: str = "metric",
        lower_spec: float | None = None,
        upper_spec: float | None = None,
        lsl: float | None = None,
        usl: float | None = None,
        target_yield: float | None = None,
        target_cpk: float | None = None,
        target_sigma: float | None = None,
        outlier_sigma: float = 3.0,
        min_samples: int | None = None,
        allow_zero_variance: bool = False,
        execute_live: bool = False,
        ssh_host: str | None = None,
        pdk: str = "",
        pdk_profile: Any | None = None,
        netlist: Any | None = None,
        num_runs: int | None = None,
        numruns: int | None = None,
        num_samples: int | None = None,
        runs: int | None = None,
        model_section: str | None = None,
        spectre_timeout: float = 180.0,
        **extra_kwargs: Any,
    ) -> dict[str, Any]:
        spec_min = extra_kwargs.pop("min", None)
        spec_max = extra_kwargs.pop("max", None)
        if extra_kwargs:
            unknown = ", ".join(sorted(extra_kwargs))
            raise ValueError(
                f"Unsupported verification_mc argument(s): {unknown}. "
                "Supported arguments: samples/values, metric, lsl/usl/lower_spec/upper_spec/min/max, "
                "min_samples, max_samples, target_cpk, target_yield, target_sigma, outlier_sigma, "
                "allow_zero_variance, execute_live, pdk, num_runs/num_samples/runs, model_section, netlist, spectre_timeout."
            )
        if lower_spec is None and lsl is None and spec_min is not None:
            lower_spec = spec_min
        if upper_spec is None and usl is None and spec_max is not None:
            upper_spec = spec_max
        run_aliases = [
            (alias_name, alias_val)
            for alias_name, alias_val in (
                ("num_runs", num_runs),
                ("numruns", numruns),
                ("num_samples", num_samples),
                ("runs", runs),
            )
            if alias_val is not None
        ]
        if len({val for _, val in run_aliases}) > 1:
            joined = ", ".join(f"{k}={v}" for k, v in run_aliases)
            raise ValueError(f"Conflicting Monte Carlo run-count aliases: {joined}")
        resolved_num_runs = run_aliases[0][1] if run_aliases else 8
        if execute_live:
            requested = resolved_num_runs
            if isinstance(requested, bool) or int(requested) != requested or not 3 <= int(requested) <= 50:
                raise ValueError("num_runs must be an integer between 3 and 50")
            profile = _resolve_profile(pdk, pdk_profile)
            body = _coerce_netlist(netlist) or _native_mc_body(pdk)
            deck = render_spectre_monte_carlo_deck(
                profile,
                numruns=int(requested),
                variations="all",
                supply_v=1.2,
                body=body,
                analysis="dcOp dc",
                seed=12345,
                model_section=model_section,
            )
            bridge = _remote_spectre_run(deck, kind="mc", ssh_host=ssh_host, timeout=spectre_timeout)
            documents = _native_documents(bridge)
            native_samples = _mc_samples_from_documents(documents, limit=int(requested))
            combined_log = "\n".join((bridge.get("stdout", ""), bridge.get("stderr", "")))
            zero_rv_hit = bool(re.search(
                r"Number of random variables:\s*0(?:\D|$)|SPECTRE-16010|Non-referenced mismatch parameters",
                combined_log,
                re.I,
            ))
            if len(native_samples) < int(requested):
                return {
                    "metric": str(metric),
                    "count": len(native_samples),
                    "samples": native_samples,
                    "passed": False,
                    "verification_status": "failed",
                    "evidence_level": "native_spectre",
                    "spectre_version": _native_version(combined_log),
                    "log_summary": _native_log_summary(combined_log),
                    "error": "; ".join(bridge.get("errors", [])) or f"Spectre returned {len(native_samples)} MC samples, expected {requested}",
                    "remote_dir": bridge.get("remote_dir"),
                    **({"model_section": model_section} if model_section else {}),
                }
            # The live contract permits a compact 3..50 run.  Do not apply the
            # offline 30-sample minimum to a native run whose requested count
            # is intentionally eight by default.
            result = self.analyze(
                native_samples,
                metric=metric,
                lower_spec=lower_spec,
                upper_spec=upper_spec,
                lsl=lsl,
                usl=usl,
                target_yield=target_yield,
                target_cpk=target_cpk,
                target_sigma=target_sigma,
                outlier_sigma=outlier_sigma,
                min_samples=min(self.min_samples, int(requested)) if min_samples is None else min_samples,
                allow_zero_variance=allow_zero_variance,
                execute_live=False,
            )
            if zero_rv_hit and not allow_zero_variance:
                result["passed"] = False
                result["status"] = "failed"
                result["verification_status"] = "failed"
                result["zero_variance_rejected"] = True
                hints = list(result.get("diagnostic_hints") or [])
                if not any(isinstance(h, Mapping) and h.get("code") == "mc_zero_variance" for h in hints):
                    hints.append({
                        "code": "mc_zero_variance",
                        "severity": "error",
                        "recommended_skill": "montecarlo-mismatch-yield",
                        "message": (
                            "Spectre Monte Carlo reported 0 active random variables / SPECTRE-16010. "
                            "Verify PDK mismatch macro devices and statistical model section."
                        ),
                    })
                result["diagnostic_hints"] = hints
                result["recommended_skill"] = "montecarlo-mismatch-yield"
            result.update({
                "samples": native_samples,
                "verification_status": "passed" if bridge.get("status") == "passed" and result.get("passed") is not False else "failed",
                "evidence_level": "native_spectre",
                "spectre_version": _native_version(combined_log),
                "log_summary": _native_log_summary(combined_log),
                "remote_dir": bridge.get("remote_dir"),
                **({"model_section": model_section} if model_section else {}),
            })
            return result
        if lsl is not None:
            lower_spec = lsl
        if usl is not None:
            upper_spec = usl
        if lower_spec is not None:
            lower_spec = _finite_number(lower_spec, "lower_spec")
        if upper_spec is not None:
            upper_spec = _finite_number(upper_spec, "upper_spec")
        if lower_spec is not None and upper_spec is not None and lower_spec >= upper_spec:
            raise ValueError("lower_spec must be less than upper_spec")
        outlier_sigma = _finite_number(outlier_sigma, "outlier_sigma")
        if target_yield is not None:
            target_yield = _finite_number(target_yield, "target_yield")
            if not 0 <= target_yield <= 1:
                raise ValueError("target_yield must be between 0 and 1")
        if target_cpk is not None:
            target_cpk = _finite_number(target_cpk, "target_cpk")
        if target_sigma is not None:
            target_sigma = _finite_number(target_sigma, "target_sigma")
            if target_sigma <= 0:
                raise ValueError("target_sigma must be positive")

        has_specs = lower_spec is not None or upper_spec is not None
        effective_target_cpk: float | None = target_cpk
        if target_cpk is None and target_yield is None and target_sigma is None:
            if has_specs:
                effective_target_cpk = 1.33
                acceptance_basis = "default_target_cpk_1.33"
            else:
                acceptance_basis = "descriptive_only"
        else:
            if effective_target_cpk is None and target_sigma is not None:
                effective_target_cpk = target_sigma / 3.0
            explicit_parts: list[str] = []
            if target_cpk is not None:
                explicit_parts.append("target_cpk")
            if target_yield is not None:
                explicit_parts.append("target_yield")
            if target_sigma is not None:
                explicit_parts.append("target_sigma")
            acceptance_basis = "explicit_" + "_and_".join(explicit_parts)

        values, labels, failed_samples = _read_samples_detailed(samples)
        total_samples = len(values) + len(failed_samples)
        invalid_sample_count = len(failed_samples)
        required = self.min_samples if min_samples is None else int(min_samples)
        if required < 1:
            raise ValueError("min_samples must be at least 1")
        if total_samples > self.max_samples:
            raise ValueError(f"Monte Carlo supports at most {self.max_samples} samples, got {total_samples}")
        if len(values) < required:
            return {
                "metric": str(metric),
                "count": len(values),
                "valid_sample_count": len(values),
                "total_sample_count": total_samples,
                "invalid_sample_count": invalid_sample_count,
                "failed_samples": failed_samples,
                "min_samples": required,
                "mean": None,
                "std": None,
                "sigma": None,
                "std_population": None,
                "minimum": None,
                "maximum": None,
                "min": None,
                "max": None,
                "median": None,
                "quantiles": {},
                "cp": None,
                "cpk": None,
                "cp_unbounded": False,
                "cpk_unbounded": False,
                "projected_yield_3sigma": None,
                "projected_yield_6sigma": None,
                "yield_3sigma": None,
                "yield_6sigma": None,
                "spec_yield": None,
                "projected_yield": None,
                "empirical_yield": None,
                "out_of_spec_count": 0,
                "outliers": [],
                "outlier_indices": [],
                "passed": None,
                "yield_pass": None,
                "cpk_pass": None,
                "target_yield": target_yield,
                "target_cpk": target_cpk,
                "target_sigma": target_sigma,
                "effective_target_cpk": effective_target_cpk,
                "acceptance_basis": acceptance_basis,
                "status": "not_evaluated",
                "verification_status": "not_evaluated",
                "reason": "insufficient_samples",
                "recommended_skill": "montecarlo-mismatch-yield",
                "diagnostic_hints": [
                    {
                        "code": "mc_insufficient_samples",
                        "severity": "warning",
                        "recommended_skill": "montecarlo-mismatch-yield",
                        "message": (
                            f"Monte Carlo requires at least {required} valid samples, "
                            f"got {len(values)} valid ({invalid_sample_count} invalid/failed). "
                            "Refusing to fabricate Cp/Cpk or yield."
                        ),
                    }
                ],
            }

        mean = fmean(values)
        sigma = stdev(values) if len(values) > 1 else 0.0
        ordered = sorted(values)
        quantiles = {
            "q00": ordered[0],
            "q01": _quantile(ordered, 0.01),
            "q05": _quantile(ordered, 0.05),
            "q25": _quantile(ordered, 0.25),
            "q50": _quantile(ordered, 0.50),
            "q75": _quantile(ordered, 0.75),
            "q95": _quantile(ordered, 0.95),
            "q99": _quantile(ordered, 0.99),
            "q100": ordered[-1],
        }
        violated_zero_sigma = False
        zero_variance_rejected = False
        if sigma == 0.0:
            if len(values) >= 2 and not allow_zero_variance:
                cp = cpk = None
                cp_unbounded = False
                cpk_unbounded = False
                in_spec = (
                    has_specs
                    and (lower_spec is None or mean >= lower_spec)
                    and (upper_spec is None or mean <= upper_spec)
                )
                raw_spec_yield = (1.0 if in_spec else 0.0) if has_specs else None
                zero_variance_rejected = True
            elif not has_specs:
                cp = cpk = None
                cp_unbounded = False
                cpk_unbounded = False
                raw_spec_yield = None
            else:
                strictly_in_spec = (lower_spec is None or mean > lower_spec) and (upper_spec is None or mean < upper_spec)
                in_spec = (lower_spec is None or mean >= lower_spec) and (upper_spec is None or mean <= upper_spec)
                if strictly_in_spec:
                    cp = cpk = None  # unbounded capability; never emit inf/nan in JSON
                    cp_unbounded = lower_spec is not None and upper_spec is not None
                    cpk_unbounded = True
                    raw_spec_yield = 1.0
                elif in_spec:
                    cp = None
                    cpk = 0.0
                    cp_unbounded = False
                    cpk_unbounded = False
                    raw_spec_yield = 1.0
                else:
                    cp = None
                    cpk = 0.0
                    cp_unbounded = False
                    cpk_unbounded = False
                    raw_spec_yield = 0.0
                    violated_zero_sigma = True
        else:
            cp = (upper_spec - lower_spec) / (6 * sigma) if lower_spec is not None and upper_spec is not None else None
            cpk_candidates = []
            if upper_spec is not None:
                cpk_candidates.append((upper_spec - mean) / (3 * sigma))
            if lower_spec is not None:
                cpk_candidates.append((mean - lower_spec) / (3 * sigma))
            cpk = min(cpk_candidates) if cpk_candidates else None
            cp_unbounded = False
            cpk_unbounded = False
            raw_spec_yield = None
            if has_specs:
                lo = _cdf(lower_spec, mean, sigma) if lower_spec is not None else 0.0
                hi = _cdf(upper_spec, mean, sigma) if upper_spec is not None else 1.0
                raw_spec_yield = max(0.0, min(1.0, hi - lo))
        # Projected coverage at a k-sigma screening window.  With explicit
        # specs, intersect the window and the spec limits.
        projected: dict[int, float] = {}
        for k in (3, 6):
            lo_value = mean - k * sigma
            hi_value = mean + k * sigma
            if lower_spec is not None:
                lo_value = max(lo_value, lower_spec)
            if upper_spec is not None:
                hi_value = min(hi_value, upper_spec)
            projected[k] = 0.0 if lo_value > hi_value else (_cdf(hi_value, mean, sigma) - _cdf(lo_value, mean, sigma) if sigma else 1.0)
        valid_fraction = (len(values) / total_samples) if total_samples > 0 else 0.0
        spec_yield = (raw_spec_yield * valid_fraction) if raw_spec_yield is not None else None
        projected_3 = projected[3] * valid_fraction
        projected_6 = projected[6] * valid_fraction
        empirical_pass_count = sum(
            1 for value in values
            if (lower_spec is None or value >= lower_spec) and (upper_spec is None or value <= upper_spec)
        )
        out_of_spec_count = (len(values) - empirical_pass_count) if has_specs else 0
        empirical_yield = (empirical_pass_count / total_samples) if (has_specs and total_samples > 0) else valid_fraction
        outliers = []
        if sigma:
            for index, (value, label) in enumerate(zip(values, labels)):
                z_score = (value - mean) / sigma
                if abs(z_score) > outlier_sigma:
                    outliers.append({"index": index, "run_id": label, "value": value, "z_score": z_score})
        yield_gate = None
        cpk_gate = None
        if target_yield is not None:
            yield_measure = spec_yield if spec_yield is not None else projected_3
            yield_gate = yield_measure >= target_yield
        if effective_target_cpk is not None:
            cpk_ok = bool(cpk_unbounded) or (cpk is not None and cpk >= effective_target_cpk)
            cpk_gate = cpk_ok and (out_of_spec_count == 0)
        if zero_variance_rejected:
            cpk_gate = False
            passed: bool | None = False
        elif violated_zero_sigma:
            cpk_gate = False
            passed = False
        else:
            passed = None if yield_gate is None and cpk_gate is None else bool((yield_gate is not False) and (cpk_gate is not False))
        verification_status = "passed" if passed is True else ("failed" if passed is False else "not_evaluated")
        diagnostic_hints: list[dict[str, Any]] = []
        if zero_variance_rejected:
            diagnostic_hints.append({
                "code": "mc_zero_variance",
                "severity": "error",
                "recommended_skill": "montecarlo-mismatch-yield",
                "message": (
                    f"Monte Carlo samples for {metric} have zero variance (std=0.0 across {len(values)} samples), "
                    "indicating statistical/mismatch random variables were not active (verify mismatch macro "
                    "devices and statistical model sections are enabled). Pass allow_zero_variance=True only for "
                    "intentional constant-sample checks."
                ),
            })
        elif verification_status == "failed":
            diagnostic_hints.append({
                "code": "mc_capability_or_yield_failed",
                "severity": "error",
                "recommended_skill": "montecarlo-mismatch-yield",
                "message": (
                    f"Monte Carlo verification failed for {metric}: "
                    f"cpk={cpk}, effective_target_cpk={effective_target_cpk}, "
                    f"out_of_spec={out_of_spec_count}, spec_yield={spec_yield}, "
                    f"invalid_samples={invalid_sample_count}/{total_samples}."
                ),
            })
        elif invalid_sample_count > 0:
            diagnostic_hints.append({
                "code": "mc_invalid_samples_present",
                "severity": "warning",
                "recommended_skill": "montecarlo-mismatch-yield",
                "message": f"Monte Carlo filtered {invalid_sample_count}/{total_samples} invalid/eval-err samples for {metric}.",
            })
        result = MonteCarloResult(
            metric=str(metric), count=len(values), mean=mean, std=sigma, minimum=ordered[0], maximum=ordered[-1],
            quantiles=quantiles, cp=cp, cpk=cpk,
            projected_yield_3sigma=projected_3, projected_yield_6sigma=projected_6, spec_yield=spec_yield,
            outliers=outliers, passed=passed, yield_pass=yield_gate, cpk_pass=cpk_gate,
        ).to_dict()
        result.update({
            "sigma": sigma,
            "std_population": math.sqrt(sum((value - mean) ** 2 for value in values) / len(values)),
            "min": ordered[0],
            "max": ordered[-1],
            "median": quantiles["q50"],
            "quantile_01": quantiles["q01"],
            "quantile_05": quantiles["q05"],
            "quantile_25": quantiles["q25"],
            "quantile_50": quantiles["q50"],
            "quantile_75": quantiles["q75"],
            "quantile_95": quantiles["q95"],
            "quantile_99": quantiles["q99"],
            "yield_3sigma": projected_3,
            "yield_6sigma": projected_6,
            "projected_yield": spec_yield if spec_yield is not None else projected_3,
            "empirical_yield": empirical_yield,
            "out_of_spec_count": out_of_spec_count,
            "valid_sample_count": len(values),
            "total_sample_count": total_samples,
            "invalid_sample_count": invalid_sample_count,
            "failed_samples": failed_samples,
            "cp_unbounded": cp_unbounded,
            "cpk_unbounded": cpk_unbounded,
            "zero_variance_rejected": zero_variance_rejected,
            "target_yield": target_yield,
            "target_cpk": target_cpk,
            "target_sigma": target_sigma,
            "effective_target_cpk": effective_target_cpk,
            "acceptance_basis": acceptance_basis,
            "outlier_indices": [item["index"] for item in outliers],
            "status": verification_status,
            "verification_status": verification_status,
            **({"model_section": model_section} if model_section else {}),
        })
        if diagnostic_hints:
            result["diagnostic_hints"] = diagnostic_hints
            result["recommended_skill"] = "montecarlo-mismatch-yield"
        return result

    analyze_samples = analyze

    run = analyze
    evaluate = analyze

    def analyze_batch(self, batch: Mapping[str, Any], **kwargs: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(batch, Mapping):
            raise TypeError("MC batch must be a mapping of metric names to samples")
        return {str(metric): self.analyze(values, metric=str(metric), **kwargs) for metric, values in batch.items()}

    def to_markdown(self, result: Mapping[str, Any] | Mapping[str, Mapping[str, Any]]) -> str:
        if result and all(isinstance(value, Mapping) for value in result.values()):
            rows = result.items()
        else:
            rows = [(result.get("metric", "metric"), result)]
        lines = ["## Monte Carlo summary", "", "| Metric | N | Mean | σ | Cp | Cpk | 3σ yield | 6σ yield | Status |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
        for metric, item in rows:
            lines.append(
                f"| {metric} | {item.get('count', '—')} | {_format_number(item.get('mean'))} | {_format_number(item.get('std', item.get('sigma')))} | "
                f"{_format_number(item.get('cp'))} | {_format_number(item.get('cpk'))} | {_format_number(item.get('projected_yield_3sigma', item.get('yield_3sigma')))} | "
                f"{_format_number(item.get('projected_yield_6sigma', item.get('yield_6sigma')))} | {item.get('passed', 'not_evaluated')} |"
            )
        return "\n".join(lines) + "\n"


def analyze_monte_carlo(samples: Any, **kwargs: Any) -> dict[str, Any]:
    return MonteCarloAnalyzer().analyze(samples, **kwargs)


def run_monte_carlo(samples: Any = None, *, execute_live: bool = False,
                    ssh_host: str | None = None, **kwargs: Any) -> dict[str, Any]:
    if isinstance(samples, Mapping) and ("samples" in samples or "execute_live" in samples):
        config = dict(samples)
        config.update(kwargs)
        samples = config.pop("samples", None)
        execute_live = bool(config.pop("execute_live", execute_live))
        ssh_host = config.pop("ssh_host", ssh_host)
        kwargs = config
    analyzer_options = {key: kwargs.pop(key) for key in ("min_samples", "max_samples") if key in kwargs}
    return MonteCarloAnalyzer(**analyzer_options).analyze(
        samples, execute_live=execute_live, ssh_host=ssh_host, **kwargs
    )


def evaluate_monte_carlo(samples: Any = None, **kwargs: Any) -> dict[str, Any]:
    return run_monte_carlo(samples, **kwargs)


def verification_mc(samples: Any = None, **kwargs: Any) -> dict[str, Any]:
    return run_monte_carlo(samples, **kwargs)


_RECOGNIZED_DCOP_KEYS = frozenset({
    "ids", "id", "i(d)", "drain_current", "current",
    "gm", "g_m", "gds", "g_ds",
    "vgs", "vds", "vth", "vt",
    "vdsat", "vds_sat", "v_dsat", "veff", "v_eff", "vov", "v_ov",
    "region", "op_region",
})


def _validate_device_mapping(name: str, values: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(values)
    lowered_keys = {str(key).strip().lower() for key in normalized}
    if not (lowered_keys & _RECOGNIZED_DCOP_KEYS):
        raise ValueError(
            f"Malformed DC OP device entry {name!r}: no recognized operating-point keys found "
            f"(got {sorted(str(k) for k in normalized)!r}). Expected one or more of: "
            "ids/id/drain_current/current, gm/g_m, gds/g_ds, vgs, vds, vth/vt, vdsat/veff/vov, region/op_region."
        )
    return normalized


def _normalise_device_rows(devices: Any) -> list[tuple[str, dict[str, Any]]]:
    if isinstance(devices, Mapping):
        if "devices" in devices and isinstance(devices["devices"], (Mapping, Sequence)) and not isinstance(
            devices["devices"], (str, bytes, bytearray)
        ):
            return _normalise_device_rows(devices["devices"])
        rows = []
        for name, values in devices.items():
            if isinstance(values, Mapping):
                rows.append((str(name), _validate_device_mapping(str(name), values)))
            elif isinstance(values, (int, float)) and not isinstance(values, bool):
                rows.append((str(name), {"ids": values}))
            else:
                raise ValueError(
                    f"Malformed DC OP device entry {name!r}: expected a mapping of operating-point fields "
                    f"(ids/id, gm, gds, vgs, vds, vth, vdsat/veff/vov, region) or numeric drain current, got {type(values).__name__}."
                )
        return rows
    if isinstance(devices, Sequence) and not isinstance(devices, (str, bytes, bytearray)):
        rows = []
        for index, item in enumerate(devices):
            if not isinstance(item, Mapping):
                raise ValueError("DC OP device rows must be mappings")
            values = dict(item)
            if "name" in values:
                name = values.pop("name")
            elif "device" in values:
                name = values.pop("device")
            elif "id" in values and isinstance(values["id"], str):
                name = values.pop("id")
            else:
                name = f"M{index + 1}"
            rows.append((str(name), _validate_device_mapping(str(name), values)))
        return rows
    raise TypeError("DC OP data must be a mapping or sequence of device mappings")


def _value(values: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in values:
            return values[key]
        for candidate, item in values.items():
            if str(candidate).lower() == key.lower():
                return item
    return default


def _native_dcop_devices(documents: Sequence[tuple[str, str]], instance_names: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
    """Flatten native ``dcOpInfo`` instance fields into checker rows."""
    fields: dict[str, dict[str, Any]] = {}
    wanted = {str(item).casefold() for item in (instance_names or ())}
    aliases = {
        "ids": "ids", "i(d)": "ids", "id": "ids", "draincurrent": "ids",
        "vgs": "vgs", "vds": "vds", "vth": "vth", "vt": "vth",
        "vdsat": "vdsat", "veff": "vdsat", "gm": "gm", "gds": "gds",
        "region": "region", "opregion": "region",
    }
    for _, document in documents:
        parsed = _parse_psf_ascii(document)
        for key, value in parsed.items():
            text = _as_text(key).strip().strip("/")
            if ":" in text:
                instance, raw_field = text.split(":", 1)
            elif "/" in text:
                instance, raw_field = text.split("/", 1)
            else:
                continue
            if wanted and instance.casefold() not in wanted:
                continue
            field_name = aliases.get(raw_field.casefold().replace("_", ""), raw_field.casefold())
            if isinstance(value, (list, tuple)):
                scalar = next((item for item in reversed(value) if isinstance(item, (int, float, str))), None)
            else:
                scalar = value
            if isinstance(scalar, complex):
                scalar = scalar.real
            if isinstance(scalar, (int, float)) and not math.isfinite(float(scalar)):
                continue
            fields.setdefault(instance, {})[field_name] = scalar
    op_keys = {"ids", "vgs", "vds", "vth", "vdsat", "gm", "gds", "region"}
    return {inst: row for inst, row in fields.items() if op_keys.intersection(row)}


class DCOPHealthChecker:
    """Classify transistor operating points and flag headroom problems."""

    def __init__(
        self,
        headroom_floor_v: float = 0.05,
        current_floor_a: float = 1e-15,
        low_gm_id: float = 5.0,
        top_noise: int = 5,
        **kwargs: Any,
    ) -> None:
        if "headroom_floor" in kwargs:
            headroom_floor_v = kwargs.pop("headroom_floor")
        if "vds_margin_floor" in kwargs:
            headroom_floor_v = kwargs.pop("vds_margin_floor")
        if kwargs:
            raise TypeError(f"unexpected DC OP checker arguments: {', '.join(sorted(kwargs))}")
        self.headroom_floor_v = _finite_number(headroom_floor_v, "headroom_floor_v")
        self.current_floor_a = _finite_number(current_floor_a, "current_floor_a")
        self.low_gm_id = _finite_number(low_gm_id, "low_gm_id")
        self.top_noise = max(1, int(top_noise))

    @staticmethod
    def _classify(values: Mapping[str, Any], ids: float, vds_margin: float | None, current_floor: float) -> str:
        region = _value(values, "region", "op_region", default=None)
        if region is not None:
            if isinstance(region, (int, float)) and not isinstance(region, bool) and math.isfinite(float(region)):
                if float(region).is_integer():
                    code = int(round(float(region)))
                    if code == 0:
                        return "cutoff"
                    if code == 1:
                        return "triode/linear"
                    if code == 2:
                        return "saturation"
                    if code == 3:
                        return "subthreshold"
            text = str(region).strip().lower().replace(" ", "_")
            if "cutoff" in text or text in {"off", "0", "0.0"}:
                return "cutoff"
            if "sub" in text or text in {"3", "3.0"}:
                return "subthreshold"
            if any(token in text for token in ("triode", "linear", "ohmic")) or text in {"1", "1.0"}:
                return "triode/linear"
            if any(token in text for token in ("sat", "active")) or text in {"2", "2.0"}:
                return "saturation"
        if abs(ids) <= current_floor:
            return "cutoff"
        vgs = _value(values, "vgs", "VGS")
        vth = _value(values, "vth", "vt", "VTH")
        if vgs is not None and vth is not None and abs(float(vgs)) - abs(float(vth)) <= 0:
            return "subthreshold"
        if vds_margin is not None and vds_margin >= 0:
            return "saturation"
        return "triode/linear"

    def check(
        self,
        devices: Any = None,
        *,
        supply_v: float | None = None,
        execute_live: bool = False,
        ssh_host: str | None = None,
        pdk: str = "",
        pdk_profile: Any | None = None,
        netlist: Any | None = None,
        instance_names: Sequence[str] | None = None,
        spectre_timeout: float = 180.0,
    ) -> dict[str, Any]:
        if execute_live:
            profile = _resolve_profile(pdk, pdk_profile)
            body = _coerce_netlist(netlist) or _dcop_default_body(pdk, supply_v or 1.2)
            deck = render_spectre_pvt_deck(profile, "TT", body=body, analysis=())
            bridge = _remote_spectre_run(deck, kind="dcop", ssh_host=ssh_host, timeout=spectre_timeout)
            documents = _native_documents(bridge)
            native_devices = _native_dcop_devices(documents, instance_names)
            combined_log = "\n".join((bridge.get("stdout", ""), bridge.get("stderr", "")))
            if not native_devices:
                return {
                    "status": "failed",
                    "verification_status": "failed",
                    "healthy": False,
                    "devices": [],
                    "alerts": [],
                    "evidence_level": "native_spectre",
                    "spectre_version": _native_version(combined_log),
                    "log_summary": _native_log_summary(combined_log),
                    "remote_dir": bridge.get("remote_dir"),
                    "error": "; ".join(bridge.get("errors", [])) or "dcOpInfo returned no transistor operating points",
                    "recommended_skill": "dcop-headroom-audit",
                    "diagnostic_hints": [
                        {
                            "code": "dcop_no_devices",
                            "severity": "error",
                            "recommended_skill": "dcop-headroom-audit",
                            "message": "dcOpInfo returned no transistor operating points.",
                        }
                    ],
                }
            result = self.check(native_devices, supply_v=supply_v, execute_live=False)
            result.update({
                "verification_status": result.get("verification_status", result.get("status", "not_evaluated")) if bridge.get("status") == "passed" else "failed",
                "evidence_level": "native_spectre",
                "spectre_version": _native_version(combined_log),
                "log_summary": _native_log_summary(combined_log),
                "remote_dir": bridge.get("remote_dir"),
            })
            return result
        rows = _normalise_device_rows(devices)
        if supply_v is not None:
            supply_v = _finite_number(supply_v, "supply_v")
        analysed: list[dict[str, Any]] = []
        alerts: list[dict[str, Any]] = []
        noise_values: list[tuple[str, float]] = []
        powers: list[float] = []
        for name, values in rows:
            ids = _finite_number(_value(values, "ids", "id", "i(d)", "drain_current", "current", default=0.0), f"{name}.ids")
            vds_raw = _value(values, "vds", "VDS", default=None)
            vds = _finite_number(vds_raw, f"{name}.vds") if vds_raw is not None else None
            vdsat_raw = _value(values, "vdsat", "vds_sat", "v_dsat", "veff", "v_eff", "vov", "v_ov", default=None)
            vdsat = abs(_finite_number(vdsat_raw, f"{name}.vdsat")) if vdsat_raw is not None else None
            vds_margin = abs(vds) - vdsat if vds is not None and vdsat is not None else None
            classification = self._classify(values, ids, vds_margin, self.current_floor_a)
            gm_raw = _value(values, "gm", "g_m", default=None)
            gm = _finite_number(gm_raw, f"{name}.gm") if gm_raw is not None else None
            gm_id = gm / abs(ids) if gm is not None and abs(ids) > self.current_floor_a else None
            explicit_power = _value(values, "power", "power_w", "p_diss", default=None)
            power = abs(_finite_number(explicit_power, f"{name}.power")) if explicit_power is not None else abs(ids * (vds if vds is not None else (supply_v or 0.0)))
            powers.append(power)
            noise = _value(values, "noise", "noise_contribution", "spot_noise", "integrated_noise", default=None)
            if isinstance(noise, Mapping):
                noise_value = sum(
                    abs(float(item))
                    for item in noise.values()
                    if isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(float(item))
                )
            elif noise is not None and not isinstance(noise, bool):
                try:
                    parsed_noise = abs(float(noise))
                    noise_value = parsed_noise if math.isfinite(parsed_noise) else 0.0
                except (TypeError, ValueError):
                    noise_value = 0.0
            else:
                noise_value = 0.0
            if noise_value > 0.0 and math.isfinite(noise_value):
                noise_values.append((name, noise_value))
            role = str(_value(values, "role", "device_role", default="")).strip().lower()
            role_tokens = set(re.findall(r"[a-z0-9_]+", role.replace("-", "_")))
            name_role = f"{name} {role}".lower()
            is_cutoff_exempt = role in {"switch_off", "dummy"} or "switch_off" in role or "dummy" in role_tokens
            is_triode_exempt = role in {"switch", "resistor"} or bool({"switch", "resistor"} & role_tokens)
            is_subth_exempt = (
                is_cutoff_exempt
                or bool({"subthreshold", "weak_inversion"} & role_tokens)
                or bool(_value(values, "allow_subthreshold", default=False))
            )
            device_alerts: list[str] = []
            if classification == "subthreshold" and not is_subth_exempt:
                device_alerts.append("subthreshold")
            elif classification == "cutoff" and not is_cutoff_exempt:
                device_alerts.append("cutoff")
            if classification == "triode/linear" and not is_triode_exempt:
                if "mirror" in name_role:
                    device_alerts.append("triode_current_mirror")
                elif "cascode" in name_role:
                    device_alerts.append("crushed_cascode")
                else:
                    device_alerts.append("triode_region")
            if not (is_cutoff_exempt or is_triode_exempt):
                if vds_margin is not None and vds_margin < self.headroom_floor_v:
                    device_alerts.append("low_headroom")
                    if "cascode" in name_role:
                        device_alerts.append("crushed_cascode")
            if gm_id is not None and gm_id < self.low_gm_id and classification not in {"cutoff", "subthreshold"} and not is_triode_exempt:
                device_alerts.append("low_gm_id")
            device = {
                "name": name,
                "ids": ids,
                "vgs": _value(values, "vgs", "VGS"),
                "vds": vds,
                "vth": _value(values, "vth", "vt", "VTH"),
                "vdsat": vdsat,
                "veff": _value(values, "veff", "v_eff", "vov", "v_ov"),
                "gm": gm,
                "gds": _value(values, "gds", "g_ds"),
                "region": _value(values, "region", "op_region"),
                "role": role or None,
                "classification": classification,
                "vds_margin": vds_margin,
                "headroom_floor_v": self.headroom_floor_v,
                "gm_id": gm_id,
                "gm_over_id": gm_id,
                "power_w": power,
                "noise_contribution": noise_value,
                "alerts": list(dict.fromkeys(device_alerts)),
                "status": "passed" if not device_alerts else "alert",
            }
            analysed.append(device)
            alerts.extend({"device": name, "code": code} for code in dict.fromkeys(device_alerts))
        total_power = sum(powers)
        for device in analysed:
            device["power_share_percent"] = (100.0 * device["power_w"] / total_power) if total_power else 0.0
            device["power_share_pct"] = device["power_share_percent"]
        ranked_noise = sorted(noise_values, key=lambda pair: pair[1], reverse=True)
        total_noise = sum(item[1] for item in ranked_noise)
        noise_contributors = [
            {
                "rank": index + 1,
                "device": name,
                "contribution": value,
                "share_percent": (100.0 * value / total_noise) if total_noise > 0.0 and math.isfinite(total_noise) else 0.0,
            }
            for index, (name, value) in enumerate(ranked_noise[: self.top_noise])
        ]
        if not analysed:
            overall_status = "not_evaluated"
        elif alerts:
            overall_status = "failed"
        else:
            overall_status = "passed"
        result: dict[str, Any] = {
            "status": overall_status,
            "verification_status": overall_status,
            "healthy": (overall_status == "passed"),
            "headroom_floor_v": self.headroom_floor_v,
            "power_total_w": total_power,
            "devices": analysed,
            "alerts": alerts,
            "noise_contributors": noise_contributors,
            "top_noise_contributors": noise_contributors,
        }
        if alerts:
            offending = sorted({item["device"] for item in alerts})
            codes = sorted({item["code"] for item in alerts})
            result["recommended_skill"] = "dcop-headroom-audit"
            result["diagnostic_hints"] = [
                {
                    "code": "dcop_operating_point_violation",
                    "severity": "error",
                    "recommended_skill": "dcop-headroom-audit",
                    "message": f"DCOP audit flagged {len(alerts)} violation(s) ({', '.join(codes)}) on devices: {', '.join(offending)}.",
                    "devices": offending,
                    "alert_codes": codes,
                }
            ]
        return result

    check_devices = check
    analyze = check
    run = check
    evaluate = check

    def to_markdown(self, result: Mapping[str, Any]) -> str:
        lines = [
            "## DC operating-point health",
            "",
            f"Status: **{result.get('status', 'not_evaluated')}**  ",
            f"Total device power: {_format_number(result.get('power_total_w'))} W",
            "",
            "| Device | Class | Ids (A) | Vds margin (V) | gm/Id | Power share | Noise | Alerts |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
        for item in result.get("devices", []):
            alerts = ", ".join(item.get("alerts", [])) or "—"
            lines.append(
                f"| {item.get('name', '—')} | {item.get('classification', '—')} | {_format_number(item.get('ids'))} | "
                f"{_format_number(item.get('vds_margin'))} | {_format_number(item.get('gm_id'))} | {_format_number(item.get('power_share_percent'))}% | "
                f"{_format_number(item.get('noise_contribution'))} | {alerts} |"
            )
        if result.get("noise_contributors"):
            lines.extend(["", "### Noise contributors", "", "| Rank | Device | Contribution | Share |", "| ---: | --- | ---: | ---: |"])
            lines.extend(f"| {item['rank']} | {item['device']} | {_format_number(item['contribution'])} | {_format_number(item['share_percent'])}% |" for item in result["noise_contributors"])
        return "\n".join(lines) + "\n"


def check_dc_op(devices: Any = None, **kwargs: Any) -> dict[str, Any]:
    if devices is None and "data" in kwargs:
        devices = kwargs.pop("data")
    checker_options = {key: kwargs.pop(key) for key in ("headroom_floor_v", "current_floor_a", "low_gm_id", "top_noise") if key in kwargs}
    return DCOPHealthChecker(**checker_options).check(devices, **kwargs)


def run_dc_op(devices: Any = None, *, execute_live: bool = False,
              ssh_host: str | None = None, **kwargs: Any) -> dict[str, Any]:
    return DCOPHealthChecker(**{key: kwargs.pop(key) for key in (
        "headroom_floor_v", "current_floor_a", "low_gm_id", "top_noise"
    ) if key in kwargs}).check(
        devices, execute_live=execute_live, ssh_host=ssh_host, **kwargs
    )


def evaluate_dc_op(devices: Any = None, **kwargs: Any) -> dict[str, Any]:
    return run_dc_op(devices, **kwargs)


def verification_dcop(devices: Any = None, **kwargs: Any) -> dict[str, Any]:
    return run_dc_op(devices, **kwargs)


DeviceDCOPHealthChecker = DCOPHealthChecker
PVTPlanner = PVTMatrixPlanner
MCAnalyzer = MonteCarloAnalyzer

