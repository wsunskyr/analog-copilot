"""Site onboarding, persistent approval plans, and historical topology ingestion."""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from typing import Annotated, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import bootstrap_probe as probe
from .native_contracts import canonical_hash, measure_limit, open_owned, validate_limit
from .pdk_config import SPECTRE_MODEL_PATH_LIMIT, pex_profile
from .pdk_registry import (DEFAULT_PDK_DIR, PV_MODES, _is_pdk_meta_file, _unique_object,
                           _validate_config, config_digest, get_pdk_config, pdk_config_dir)

try:
    from .pdk_config import target_profile
except ImportError:  # Keep legacy sizing fallback tests and older consumers importable.
    target_profile = None


_NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
_PDK = r"^[a-z][a-z0-9_-]{0,63}$"
_SHA = r"^[a-f0-9]{64}$"
_SESSION = r"[a-f0-9]{32}"
_NAME_FIELD = Annotated[str, Field(pattern=_NAME, max_length=64)]
_SHA_FIELD = Annotated[str, Field(pattern=_SHA, max_length=64)]
_IMPORT_LIMIT = 16 * 1024 * 1024
_TOOLS = ("virtuoso", "spectre", "calibre", "spfchecker", "Xvfb", "dbus-run-session", "bsub")
_RUNTIME_PLAN_FIELDS = {"read_roots", "pdk_roots", "resolved_pdk_roots", "machine_sha256", "symlinks"}
_REVALIDATE_SITE = "site_revalidation_required: preview and commit a new onboarding session for this PDK"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class OnboardingSpec(_Model):
    schema_version: Literal[1] = 1
    site_id: _NAME_FIELD
    pdk_id: Annotated[str, Field(pattern=_PDK, max_length=64)]
    host_profile: _NAME_FIELD
    bridge_profile: _NAME_FIELD | None = None
    scope: Literal["spectre_baseline", "analog_pv"]
    config: dict | None = None


class OnboardingSession(_Model):
    id: str
    revision: int
    state: Literal["created", "scanned", "validated", "committed"]
    spec: OnboardingSpec
    inventory: dict = Field(default_factory=dict)
    capability_matrix: dict = Field(default_factory=dict)
    issues: list[dict] = Field(default_factory=list)
    plan_sha256: _SHA_FIELD | None = None
    config_sha256: _SHA_FIELD | None = None
    admission_sha256: _SHA_FIELD | None = None


class _Revision(_Model):
    expected_revision: Annotated[int, Field(ge=0)]


class _Update(_Revision):
    config: dict


class _Commit(_Revision):
    plan_sha256: _SHA_FIELD


class _ImportPreview(_Model):
    filename: Annotated[str, Field(max_length=255)]
    content_utf8: str
    subckt: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    verification_tier: Literal["draft", "verified"]
    contract: dict | None = None

    @field_validator("filename")
    @classmethod
    def _basename(cls, value):
        if (not value or Path(value).name != value or "\\" in value or not value.isprintable()
                or Path(value).suffix.lower() not in {".cdl", ".sp", ".spi", ".spice", ".scs", ".json"}):
            raise ValueError("Use a basename for a CDL/SPICE, Spectre or OA JSON export")
        return value


class _ImportCommit(_Model):
    import_id: Annotated[str, Field(pattern=f"^{_SESSION}$", max_length=32)]
    preview_sha256: _SHA_FIELD
    notes: Annotated[str, Field(max_length=4096)] = ""


class OnboardingError(ValueError):
    def __init__(self, status, message, *, session=None, health=None):
        super().__init__(message)
        self.status = status
        self.detail = {"message": message}
        if session is not None:
            self.detail["session"] = session.model_dump()
        if health is not None:
            self.detail["health"] = health


class _FieldError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


class _SiteRevalidationRequired(ValueError):
    def __init__(self):
        super().__init__(_REVALIDATE_SITE)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_json(path, value):
    name = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".onboarding-", delete=False) as stream:
            name = stream.name
            json.dump(value, stream, ensure_ascii=True, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync_directory(path.parent)
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)


@contextmanager
def _locked(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _directory(path, *, private=False):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if private and (path.is_symlink() or path.stat().st_mode & 0o077):
        raise OnboardingError(503, f"Onboarding state directory is not private: {path.name}")
    return path


def _tool_status(row, checked_at, license_receipt=None, run_receipt=None):
    row = row or {}
    return {"status": "detected" if row else "not_detected", "path": row.get("path"),
            "resolved_path": row.get("resolved_path"), "version": row.get("version"),
            "version_source": row.get("version_source", "unresolved"), "checked_at": checked_at,
            "detected": bool(row), "licensed": "licensed" if license_receipt else "unprobed",
            "executed": "completed" if run_receipt else "unprobed",
            "license_receipt": license_receipt["receipt_sha256"] if license_receipt else None,
            "execution_receipt": run_receipt["receipt_sha256"] if run_receipt else None}


def _request(role, path, kind="file", **details):
    return {"role": role, "path": path, "kind": kind, **details}


def _valid_sha(value):
    return isinstance(value, str) and re.fullmatch(_SHA, value) is not None


def _qualified_tool(name, row, checksum, aliases):
    if not isinstance(row, dict) or not checksum or row.get("tool_sha256") != checksum:
        return None, None
    licensed, executed = row.get("license"), row.get("execution")

    def anchored(record, phase):
        if not isinstance(record, dict) or not isinstance(record.get("receipt_path"), str):
            return False
        checksum = record.get("receipt_sha256")
        return _valid_sha(checksum) and aliases.get(f"site.receipt:{name}/{phase}", {}).get(record["receipt_path"]) == checksum

    if not anchored(licensed, "license") or licensed.get("status") != "licensed":
        return None, None
    if (not anchored(executed, "execution") or executed.get("status") != "completed"
            or executed.get("termination_verified") is not True or type(executed.get("exit_code")) is not int
            or executed["exit_code"] != 0 or not _valid_sha(executed.get("receipt_sha256"))
            or licensed["receipt_sha256"] == executed["receipt_sha256"] or not isinstance(row.get("build"), str)
            or not row["build"].strip()):
        return licensed, None
    return licensed, executed


class _BaselineReceiptVerifier:
    """Verify onboarding evidence without changing how the library trusts other producers."""

    def __init__(self, settings, library):
        self.settings = settings
        self.library = library
        self.fallback = library.receipt_verifier

    def __call__(self, receipt):
        payload = {key: value for key, value in receipt.items() if key not in {"receipt_sha256", "receipt_ref"}}
        if receipt.get("source_kind") != "onboarding_baseline":
            if self.fallback is not None:
                return self.fallback(receipt)
            self.library._native_receipt(receipt, payload)
            return True
        proof_id = receipt.get("proof_id", "")
        if not isinstance(proof_id, str) or not re.fullmatch(_SESSION, proof_id):
            return False
        try:
            root = self.settings.data_dir / "onboarding/baselines" / proof_id
            with open_owned(root, "receipt.json") as (stream, size):
                stored = json.load(stream) if size <= 256 * 1024 else None
            if stored != receipt or canonical_hash(payload) != receipt["receipt_sha256"]:
                return False
            ref, = receipt["artifact_refs"]
            if ref["path"] != "operating_points.json":
                return False
            with open_owned(root, ref["path"]) as (stream, size):
                if size != ref["bytes"] or size > 256 * 1024 or hashlib.file_digest(stream, "sha256").hexdigest() != ref["sha256"]:
                    return False
            native = native_admission(self.settings, "spectre", receipt["target_key"])
            return native is not None and native["admission_sha256"] == receipt["admission_sha256"]
        except (KeyError, OSError, ValueError):
            return False


class OnboardingService:
    def __init__(self, settings, topologies=None):
        self.settings = settings
        self.topologies = topologies
        self.root = settings.data_dir / "onboarding"
        if hasattr(topologies, "receipt_verifier") and not isinstance(topologies.receipt_verifier, _BaselineReceiptVerifier):
            topologies.receipt_verifier = _BaselineReceiptVerifier(settings, topologies)

    def _builtin_local_host_profile(self):
        """Synthesize a clean built-in local host profile on fresh machines."""
        from .settings import configured_readonly_prefixes

        ro_roots = (*configured_readonly_prefixes(self.settings), "/tools")
        candidates = [
            str(Path(path).resolve())
            for path in dict.fromkeys((*ro_roots, str(self.settings.root)))
            if Path(path).is_dir()
        ]
        read_roots = probe._roots(candidates or [str(self.settings.root)])
        tool_paths = {}
        for tool in _TOOLS:
            located = shutil.which(tool)
            if located:
                tool_paths[tool] = str(Path(located).resolve())
        pdk_root_set = {str(Path(p).resolve()) for p in ro_roots if Path(p).is_dir()}
        return {
            "kind": "local",
            "ssh_alias": None,
            "max_depth": 8,
            "scan_roots": read_roots,
            "pdk_roots": [p for p in read_roots if p in pdk_root_set],
            "read_roots": read_roots,
            "tool_paths": tool_paths,
            "tool_dependencies": {},
            "qualifications": {},
        }

    def recommend_deployment_mode(self, **kwargs):
        """Expose local/SSH deployment mode recommendation without altering OpenAPI routes."""
        kwargs.setdefault("port", getattr(self.settings, "port", 18440))
        return probe.recommend_deployment_mode(**kwargs)

    def _host(self, spec):
        host = self.settings.onboarding_host_profiles.get(spec.host_profile)
        if host is None and spec.host_profile == "local" and not self.settings.onboarding_host_profiles:
            return self._builtin_local_host_profile()
        if host is None:
            raise _FieldError("host_profile", "Select an administrator-registered host profile")
        return host

    def _bridge(self, spec):
        if spec.bridge_profile is None:
            return None
        bridge = self.settings.onboarding_bridge_profiles.get(spec.bridge_profile)
        if bridge is None or bridge["host_profile"] != spec.host_profile:
            raise _FieldError("bridge_profile", "Select a registered bridge for this host")
        return bridge

    def _session_path(self, session_id):
        if not isinstance(session_id, str) or not re.fullmatch(_SESSION, session_id):
            raise OnboardingError(404, "Unknown onboarding session")
        return self.root / session_id / "session.json"

    def _load(self, session_id):
        path = self._session_path(session_id)
        try:
            return _read_json(path)
        except FileNotFoundError as exc:
            raise OnboardingError(404, "Unknown onboarding session") from exc

    def _save(self, state):
        _atomic_json(self._session_path(state["id"]), state)

    @contextmanager
    def _transaction(self, session_id):
        path = self._session_path(session_id)
        if not path.parent.is_dir():
            raise OnboardingError(404, "Unknown onboarding session")
        with _locked(path.parent / ".lock"):
            yield self._load(session_id)

    @staticmethod
    def _public(state):
        return OnboardingSession.model_validate({key: value for key, value in state.items() if not key.startswith("_")})

    @staticmethod
    def _revision(state, revision):
        if revision != state["revision"]:
            raise OnboardingError(409, "Onboarding revision differs from expected_revision")
        if state["state"] == "committed" or state.get("_pending_commit"):
            raise OnboardingError(409, "This session already has a commit in progress or completed")

    def _invalidate(self, state, issue=None):
        state.update(plan_sha256=None, config_sha256=None, admission_sha256=None, issues=[issue] if issue else [])
        if state["state"] != "created":
            state["state"] = "scanned"
        state.pop("_plan", None)

    def _fail(self, state, status, field, message):
        self._invalidate(state, {"field": field, "message": message})
        state["revision"] += 1
        self._save(state)
        raise OnboardingError(status, message, session=self._public(state))

    def create(self, spec):
        try:
            self._host(spec)
            self._bridge(spec)
            config_digest(spec.model_dump())
        except ValueError as exc:
            raise OnboardingError(422, str(exc)) from exc
        session = OnboardingSession(id=uuid.uuid4().hex, revision=0, state="created", spec=spec,
                                    capability_matrix=probe.capability_profile(root=self.settings.root))
        _directory(self.root, private=True)
        path = self._session_path(session.id)
        path.parent.mkdir(mode=0o700)
        _sync_directory(self.root)
        self._save(session.model_dump())
        return session

    def get(self, session_id):
        return self._public(self._load(session_id))

    def find_approval(self, spec, plan_sha):
        directory = str(pdk_config_dir())
        declaration = spec.model_dump()
        matches = []
        for path in sorted(self.root.glob("*/session.json")):
            if not re.fullmatch(_SESSION, path.parent.name):
                continue
            state = self._load(path.parent.name)
            if (state.get("plan_sha256") == plan_sha and state.get("spec") == declaration
                    and state.get("_plan", {}).get("directory") == directory):
                matches.append((state["state"] == "committed", path.stat().st_mtime_ns, state))
        if not matches:
            raise OnboardingError(409, "No approved preview matches this declaration, directory and plan_sha256")
        _, _, selected = max(matches, key=lambda match: match[:2])
        return self._public(selected)

    def _bridge_matrix(self, spec, *, calibre_ready=False):
        bridge = self._bridge(spec)
        evaluator = None
        if bridge and bridge["mode"] == "attached" and self.settings.virtuoso_bridge_mcp:
            ctx = SimpleNamespace(settings=self.settings, cancelled=lambda: False)
            evaluator = lambda skill: probe.query_attached_virtuoso(ctx, skill, profile=spec.bridge_profile,
                                                                    expected_target=bridge["target"])
        matrix = probe.capability_profile(evaluator, root=self.settings.root, calibre_ready=calibre_ready)
        identity = matrix.get("virtuoso_endpoint")
        if evaluator and matrix["probe_status"] in ("complete", "partial") and (
                not isinstance(identity, dict) or identity.get("profile") != spec.bridge_profile
                or identity.get("target") != bridge["target"]):
            raise probe.ProbeUnavailable("The symbol response lacks the registered Virtuoso endpoint identity")
        return matrix, {"profile": spec.bridge_profile, "mode": bridge["mode"] if bridge else None,
                        "probe_status": matrix["probe_status"], "identity": identity}

    def scan(self, session_id, revision):
        with self._transaction(session_id) as state:
            self._revision(state, revision)
            spec = OnboardingSpec.model_validate(state["spec"])
            try:
                host = self._host(spec)
                inventory = self._host_call(host, probe._host_inventory, (
                    host["scan_roots"], host["pdk_roots"], host["max_depth"], False, host["tool_paths"], False))
                tool_candidates = inventory.pop("tools")
                inventory.pop("home", None)
                # DesignDM discovery is part of the read-only host inventory.
                # Keep a local fallback for older host probes that predate the
                # v1.4 field so session records remain forward compatible.
                inventory.setdefault(
                    "design_dm",
                    probe.design_dm_probe(host["scan_roots"] + host["pdk_roots"], tool_paths=host["tool_paths"]),
                )
                matrix, bridge = self._bridge_matrix(spec)
            except _FieldError as exc:
                self._fail(state, 422, exc.field, str(exc))
            except (probe.ProbeUnavailable, KeyError) as exc:
                self._fail(state, 503, "host_profile", str(exc))
            checked_at = _now()
            inventory.update(ssh_reachable=True if host["kind"] == "ssh" else None, bridge=bridge,
                             checked_at=checked_at, tool_candidates=tool_candidates,
                             tools={name: _tool_status(next(iter(tool_candidates.get(name, ())), None), checked_at)
                                    for name in _TOOLS})
            inventory["pdk_candidates"] = [{**summary, "config": config} for _, config, summary in
                                           probe._drafts(inventory, host["scan_roots"], host["pdk_roots"])]
            self._invalidate(state)
            state.update(state="scanned", inventory=inventory, capability_matrix=matrix, revision=revision + 1)
            self._save(state)
            return self._public(state)

    def update_profile(self, session_id, revision, config):
        with self._transaction(session_id) as state:
            self._revision(state, revision)
            try:
                config_digest(config)
                if config.get("pdk_id", state["spec"]["pdk_id"]) != state["spec"]["pdk_id"]:
                    raise _FieldError("config.pdk_id", "Declaration and session PDK IDs differ")
                if "site_admission" in config or "config_sha256" in config:
                    raise _FieldError("config", "The service generates admission and configuration fingerprints")
            except ValueError as exc:
                self._fail(state, 422, getattr(exc, "field", "config"), str(exc))
            state["spec"]["config"] = config
            self._invalidate(state)
            state["revision"] += 1
            self._save(state)
            return self._public(state)

    @staticmethod
    def _host_call(host, function, arguments, *, timeout=90):
        return probe.run_host_probe(function, arguments, ssh_alias=host.get("ssh_alias"), timeout=timeout)

    def _prior(self, pdk_id):
        directory = pdk_config_dir()
        path = directory / f"{pdk_id}.json"
        if path.is_symlink():
            raise ValueError("A PDK configuration cannot be a symbolic link")
        if not path.exists():
            return None
        config = _read_json(path)
        _validate_config(config)
        if config["pdk_id"] != pdk_id:
            raise ValueError("Existing declaration filename and PDK ID differ")
        return config_digest(config)

    def _candidate(self, spec):
        candidate = spec.config
        if candidate is None:
            try:
                candidate = _registry().get(spec.pdk_id) or get_pdk_config(spec.pdk_id, DEFAULT_PDK_DIR)
            except ValueError as exc:
                raise _FieldError("config", "Supply a complete PDK declaration for this candidate") from exc
            candidate.pop("config_sha256")
            candidate.pop("site_admission", None)
        if candidate.get("pdk_id") != spec.pdk_id or "site_admission" in candidate or "config_sha256" in candidate:
            raise _FieldError("config", "Supply the declaration for the selected PDK without generated fingerprints")
        try:
            _validate_config(candidate)
        except ValueError as exc:
            raise _FieldError("config", str(exc)) from exc
        if "oa" not in candidate:
            raise _FieldError("config.oa", "Supply the OA library directory and tech.db path")
        if spec.scope == "spectre_baseline":
            pv = candidate["pv"]
            availability = {stack: {mode: "staged" if status == "available" else status
                                    for mode, status in modes.items()} for stack, modes in pv["availability"].items()}
            candidate = {**candidate, "pv": {**pv, "availability": availability}, "dspf": None}
        return candidate

    def _proof(self, spec, candidate, inventory):
        inventory = {**inventory, "tools": dict(inventory["tools"])}
        host = self._host(spec)
        stack = candidate["default_metal_stack"]
        target = f"{spec.pdk_id}/{stack}"
        oa = candidate["oa"]
        library = candidate["oa_tech_lib"]
        cds_lib = host.get("cds_lib")
        if cds_lib is None:
            matches = [path for path, bindings in inventory["cds_libs"].items() if bindings.get(library) == oa["library_path"]]
            if len(matches) != 1:
                raise _FieldError("config.oa", "The site must select a cds.lib that uniquely binds the OA library")
            cds_lib = matches[0]
        masters = sorted({row["master"] for row in candidate.get("device_targets", {}).get("roles", {}).values() if row})
        oa_check = {"library": library, "library_path": oa["library_path"], "techfile": oa["techfile_path"],
                    "cds_lib": cds_lib, "libraries": sorted({library, *(item.split("/")[0] for item in masters)}),
                    "masters": masters}

        spectre = candidate["spectre"]
        models = [(spectre["model_file"], section) for section in spectre["sections"]]
        if spectre["default_section"] is None:
            models.extend((row["model_file"], row["section"]) for row in spectre["nominal_model_files"])
        layers = {**candidate["pin_layers"], **candidate["routing_layers"]}
        requests = [_request("layout.layermap", candidate["layermap"], "layermap", layers=layers)]
        requests.extend(_request(f"spectre.model:{section}", path, "model", section=section)
                        for path, section in sorted(set(models)))
        tools = ("spectre",)
        if spec.scope == "analog_pv":
            if any(candidate["pv"]["availability"][stack][mode] != "available" for mode in PV_MODES):
                raise _FieldError("config.pv.availability", "Analog PV requires available DRC, LVS and xRC for the selected stack")
            dspf = candidate.get("dspf")
            if not dspf or dspf["stack"] != stack:
                raise _FieldError("config.dspf", "Analog PV requires the same-stack DSPF profile")
            tools += ("calibre", "spfchecker")
            for tool in tools[1:]:
                if dspf[tool] != host["tool_paths"].get(tool):
                    raise _FieldError(f"config.dspf.{tool}", "Use the site's registered executable for this tool")
            requests.extend(self._pv_requests(candidate, stack))
        for name in tools:
            if not (path := host["tool_paths"].get(name)):
                raise _FieldError(f"tools.{name}", "A site administrator must register the execution entry point")
            requests.append(_request(f"tool.{name}", path, "executable"))
            requests.extend(_request(f"tool.{name}.dependency", path) for path in host["tool_dependencies"].get(name, ()))
        if qualification := host["qualifications"].get(target):
            requests.append(_request("site.qualification", qualification, "qualification"))
        fingerprint = self._host_call(host, probe._host_fingerprint,
                                      (host["read_roots"], requests, oa_check, host["pdk_roots"]))
        if "error" in fingerprint:
            raise _FieldError("config.inputs", fingerprint["error"])
        inputs = fingerprint["inputs"]
        context = {"schema_version": 1, "site_id": spec.site_id, "host_profile": spec.host_profile,
                   "bridge_profile": spec.bridge_profile, "pdk_id": spec.pdk_id, "stack": stack, "scope": spec.scope,
                   "declaration_sha256": config_digest(candidate)}
        closure = config_digest({**context, "inputs": [row for row in inputs if not row["role"].startswith("site.")]})
        qualification = fingerprint.get("qualification")
        qualification = qualification if isinstance(qualification, dict) else {}
        evidence = qualification.get("tools", {})
        if any(qualification.get(k) != v for k, v in context.items()) or qualification.get("input_closure_sha256") != closure:
            evidence = {}
        aliases = fingerprint["aliases"]
        checked_at = _now()
        issues = []
        for tool in tools:
            role = f"tool.{tool}"
            path = host["tool_paths"][tool]
            row = next(row for row in inputs if row["role"] == role)
            detected = next((item for item in inventory["tool_candidates"].get(tool, ())
                             if item["path"] == path and item["resolved_path"] == row["resolved_path"]), {})
            record = evidence.get(tool) if isinstance(evidence, dict) else None
            license_receipt, run_receipt = _qualified_tool(tool, record, aliases[role][path], aliases)
            if not detected:
                issues.append({"field": f"tools.{tool}.detected", "message": "The registered executable differs from the scan"})
            if not license_receipt:
                issues.append({"field": f"tools.{tool}.licensed", "message": "No license receipt matches this tool and input closure"})
            elif not run_receipt:
                issues.append({"field": f"tools.{tool}.executed", "message": "No completed execution receipt matches this input closure"})
            inventory["tools"][tool] = _tool_status(detected, checked_at, license_receipt, run_receipt)
            if run_receipt:
                inventory["tools"][tool].update(version=record["build"], version_source="execution_receipt")
        inventory.update(input_closure_sha256=closure, input_fingerprints=inputs, checked_at=checked_at,
                         declaration_sha256=context["declaration_sha256"],
                         oa_binding={"status": "verified", "library": library, "stack": stack,
                                     "masters": masters, "views": ["symbol", "spectre"]},
                         model_sections={"status": "verified", "entries": [list(pair) for pair in sorted(set(models))]})
        native = {}
        if not issues:
            try:
                native = self._native(candidate, spec, host, fingerprint, evidence, closure)
            except _FieldError as exc:
                issues.append({"field": exc.field, "message": str(exc)})
        matrix, bridge = self._bridge_matrix(spec, calibre_ready=bool(native.get("pex")))
        inventory.update(bridge=bridge, pv={"status": "verified" if native.get("pex") else "staged",
                                            "scope": spec.scope, "availability": candidate["pv"]["availability"][stack]})
        if bridge["mode"] == "attached" and matrix["probe_status"] in ("unavailable", "invalid"):
            raise probe.ProbeUnavailable("Selected Virtuoso attachment could not be identified")
        context.pop("pdk_id")
        admission = {**context, "inputs": inputs}
        admission["admission_sha256"] = config_digest(admission)
        config = {**candidate, "site_admission": admission}
        _validate_config(config)
        return {"config": config, "native": native, "requests": requests, "oa_check": oa_check, "aliases": aliases,
                "read_roots": host["read_roots"], "pdk_roots": host["pdk_roots"],
                **{key: fingerprint[key] for key in ("machine_sha256", "symlinks", "resolved_pdk_roots")},
                "host_sha256": config_digest(host), "bridge_sha256": config_digest(self._bridge(spec)),
                "closure_sha256": closure, "inventory": inventory, "matrix": matrix, "issues": issues}

    @staticmethod
    def _pv_requests(config, stack):
        from .virtuoso_vxl_pv import PV_ADMISSION_FILES

        requests = []
        for mode in PV_MODES:
            stage = config["pv"][mode]
            aux = {name: f"{stage['aux_dir']}/{name}" for name in stage["aux_files"]}
            for item in stage["extra_aux"]:
                name = PurePosixPath(item).name if isinstance(item, str) else item["dst"]
                aux[name] = item if isinstance(item, str) else item["src"]
            if mode in ("drc", "lvs") and (conflicts := sorted(aux.keys() & PV_ADMISSION_FILES)):
                raise _FieldError(f"config.pv.{mode}", f"Calibre auxiliary target conflicts with job files: {conflicts[0]}")
            requests.extend(_request(f"pv.{mode}.aux:{name}", path, "auto") for name, path in aux.items())
            if mode != "pex":
                requests.append(_request(f"pv.{mode}.deck", stage["deck"], "pv_deck",
                                         namespace=aux, scope=mode, staged_path="runset"))
        dspf = config["dspf"]
        requests.append(_request("pv.pex.layermap", dspf["layermap"]))
        for corner in dspf["rc_corners"]:
            rules = config["spectre"]["rc_corners"][corner][stack]
            requests.extend(_request(f"pv.pex.rc:{corner}/{name}", path) for name, path in rules.items())
            profile = pex_profile(config, stack, corner, dspf["modes"][0])
            requests.append(_request("pv.pex.deck", profile.deck, "pv_deck", namespace=profile.aux_by_relative_name,
                                     scope=f"pex:{corner}", staged_path="runset"))
        return requests

    @staticmethod
    def _native(candidate, spec, host, fingerprint, evidence, closure):
        from .native_contracts import relative_parts
        from .post_sim import ANALYSIS_FILES

        spectre = evidence["spectre"]
        launcher = host["tool_paths"]["spectre"]
        if not re.fullmatch(r"/[A-Za-z0-9_./+-]+", launcher):
            raise _FieldError("tools.spectre.path", "The native Spectre launcher path has unsupported characters")
        files = spectre["execution"].get("analysis_files", {})
        if not isinstance(files, dict) or "dc" not in files or files.keys() - ANALYSIS_FILES.keys():
            raise _FieldError("tools.spectre.executed", "Approval needs native DC output and a supported analysis file map")
        try:
            for file in files.values():
                relative_parts(file)
        except (TypeError, ValueError) as exc:
            raise _FieldError("tools.spectre.executed", "Invalid native analysis output path") from exc
        model_files = {}
        for role, entries in fingerprint["aliases"].items():
            if role.startswith("spectre.model:"):
                model_files.update(entries)
        model_files.update({row["resolved_path"]: row["sha256"] for row in fingerprint["inputs"]
                            if row["role"].startswith("spectre.model:")})
        if len(model_files) > SPECTRE_MODEL_PATH_LIMIT:
            raise _FieldError("config.spectre", f"The selected sections have {len(model_files)} model paths. "
                               f"Maestro and Post-Sim support at most {SPECTRE_MODEL_PATH_LIMIT}.")
        native = {"spectre": {"launcher": launcher, "build": spectre["build"],
                              "models": model_files, "analysis_files": files}}
        if spec.scope == "analog_pv":
            native["pex"] = OnboardingService._native_pex(candidate, fingerprint, evidence, closure)
            for marker in ("checker_marker", "dspf_binding_marker"):
                text = spectre["execution"].get(marker)
                if isinstance(text, str) and text.strip():
                    native["spectre"][marker] = text
        return native

    @staticmethod
    def _native_pex(candidate, fingerprint, evidence, closure):
        from .native_contracts import canonical_hash, relative_parts
        from .pex_dspf import PHASE_NAMES

        aliases = fingerprint["aliases"]
        phase_receipts = fingerprint["phase_receipts"]
        dspf = candidate["dspf"]
        result = {}

        def phase(group, name):
            role = f"site.phase:{group}/{name}"
            group_index = evidence["calibre"]["execution"].get(group, {})
            ref = group_index.get(name) if isinstance(group_index, dict) else None
            record = phase_receipts.get(role, {})
            if (not isinstance(ref, dict) or not isinstance(ref.get("receipt_path"), str)
                    or not _valid_sha(ref.get("receipt_sha256"))
                    or aliases.get(role, {}).get(ref["receipt_path"]) != ref["receipt_sha256"]
                    or record.get("schema_version") != 1 or record.get("phase") != f"{group}/{name}"
                    or record.get("input_closure_sha256") != closure
                    or record.get("tool_sha256") != evidence["calibre"]["tool_sha256"]
                    or type(record.get("exit_code")) is not int or record["exit_code"] != 0
                    or record.get("execution_status") != "succeeded" or record.get("verification_status") != "passed"
                    or record.get("termination_verified") is not True):
                return None
            return record

        if not all(phase("runs", name) for name in ("drc", "lvs")):
            raise _FieldError("tools.calibre.executed", "Calibre qualification needs matching DRC and LVS receipts")
        for corner in dspf["rc_corners"]:
            for mode in dspf["modes"]:
                receipt = phase("xrc", f"{corner}/{mode}") or {}
                try:
                    profile = pex_profile(candidate, dspf["stack"], corner, mode)
                    marks, outputs = receipt["terminal_markers"], receipt["required_outputs"]
                    if (receipt.get("checker_sha256") != evidence["spfchecker"]["tool_sha256"]
                            or not _valid_sha(receipt["connectivity_sha256"])
                            or not isinstance(receipt["ground"], str) or not receipt["ground"].strip()
                            or set(marks) != set(PHASE_NAMES) or outputs.keys() - set(PHASE_NAMES)
                            or not all(isinstance(mark, str) and mark.strip() for mark in marks.values())
                            or not all(isinstance(paths, list) for paths in outputs.values())
                            or not all(outputs.get(phase) for phase in ("prepare_lvs", "pdb"))):
                        raise ValueError("Invalid xRC evidence")
                    for paths in outputs.values():
                        for path in paths:
                            relative_parts(path.replace("{primary_cell}", "fixture"))
                    auxiliary = {}
                    for name, path in profile.aux_by_relative_name.items():
                        role = f"pv.pex.rc:{corner}/xrc_rules" if name == "rules" else f"pv.pex.aux:{name}"
                        entries = aliases[role]
                        if path in entries:
                            auxiliary[name] = entries[path]
                        else:
                            # xRC hashes directory auxiliaries as a sorted relative path -> content digest map.
                            directory = PurePosixPath(path)
                            auxiliary[name] = canonical_hash({PurePosixPath(p).relative_to(directory).as_posix(): sha
                                                              for p, sha in entries.items()})
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    raise _FieldError("tools.calibre.executed", f"Incomplete xRC qualification for {corner}/{mode}") from exc
                result[f"{corner}/{mode}"] = {
                    "profile_sha256": profile.profile_sha256, "deck_sha256": aliases["pv.pex.deck"][profile.deck],
                    "lvs_deck_sha256": aliases["pv.lvs.deck"][profile.lvs_deck],
                    "layermap_sha256": aliases["pv.pex.layermap"][profile.layermap], "auxiliary_sha256": auxiliary,
                    "engine_build": evidence["calibre"]["build"], "checker_build": evidence["spfchecker"]["build"],
                    **{key: receipt[key] for key in ("connectivity_sha256", "ground", "terminal_markers", "required_outputs")},
                }
        return result

    def validate(self, session_id, revision):
        with self._transaction(session_id) as state:
            self._revision(state, revision)
            if state["state"] != "scanned" and state["state"] != "validated":
                raise OnboardingError(422, "Scan the selected host before validating the declaration")
            spec = OnboardingSpec.model_validate(state["spec"])
            try:
                candidate = self._candidate(spec)
                proof = self._proof(spec, candidate, state["inventory"])
                prior = self._prior(spec.pdk_id)
            except probe.ProbeUnavailable as exc:
                self._fail(state, 503, "backend", str(exc))
            except (OSError, ValueError) as exc:
                self._fail(state, 422, getattr(exc, "field", "config"), str(exc))
            state.update(inventory=proof.pop("inventory"), capability_matrix=proof.pop("matrix"))
            state.pop("_plan", None)
            if issues := proof.pop("issues"):
                self._invalidate(state)
                state.update(issues=issues, revision=revision + 1)
                self._save(state)
                raise OnboardingError(422, issues[0]["message"], session=self._public(state))
            config_sha = config_digest(proof["config"])
            admission_sha = proof["config"]["site_admission"]["admission_sha256"]
            plan_sha = config_digest({"candidate_sha256": config_digest(candidate), "prior_config_sha256": prior,
                                      "admission_sha256": admission_sha})
            state.update(state="validated", revision=revision + 1, plan_sha256=plan_sha,
                         config_sha256=config_sha, admission_sha256=admission_sha, issues=[],
                         _plan={**proof, "prior_config_sha256": prior, "directory": str(pdk_config_dir())})
            self._save(state)
            return self._public(state)

    def _output_dir(self, spec):
        from .settings import configured_readonly_prefixes

        path = pdk_config_dir()
        host = self._host(spec)
        roots = [*host["read_roots"], *host["pdk_roots"]]
        git_dirs = (parent / ".git" for parent in (path, *path.parents))
        if (path == DEFAULT_PDK_DIR or any(git.is_file() or (git / "HEAD").is_file() for git in git_dirs)
                or any(path.is_relative_to(prefix) for prefix in configured_readonly_prefixes(self.settings))
                or host["kind"] == "local" and any(path.is_relative_to(Path(root).resolve()) for root in roots)):
            raise OnboardingError(422, "Set EDASTACK_PDK_CONFIG_DIR to a site configuration directory outside Git and installations")
        return path

    @staticmethod
    def _legacy_declarations(directory, selected):
        files = [path for path in directory.glob("*.json") if not _is_pdk_meta_file(path)]
        known = set()
        for path in files:
            existing = _read_json(path)
            if _is_pdk_meta_file(path, existing):
                continue
            _validate_config(existing)
            pdk_id = existing["pdk_id"]
            if pdk_id in known or pdk_id == selected and path.stem != selected:
                raise OnboardingError(409, "Site registry contains a conflicting PDK declaration")
            known.add(pdk_id)
        needed = [path for path in DEFAULT_PDK_DIR.glob("*.json")
                  if not _is_pdk_meta_file(path) and path.stem not in known and path.stem != selected]
        if {path.name for path in needed} & {path.name for path in files}:
            raise OnboardingError(409, "A legacy declaration filename is already used by a different PDK")
        return needed

    def _admission_locator(self, admission_sha, directory=None):
        identity = config_digest([str(directory or pdk_config_dir()), admission_sha])
        return self.root / "admissions" / f"{identity}.json"

    def _finish_commit(self, state, directory, *, recovered=False):
        receipt = state["_pending_commit"]["receipt"]
        spec = OnboardingSpec.model_validate(state["spec"])
        plan = state["_plan"]
        locator = self._admission_locator(state["admission_sha256"], directory)
        owner = {"id": state["id"], "config_sha256": state["config_sha256"]}
        if recovered:
            try:
                observed = _read_json(locator)
            except (OSError, ValueError) as exc:
                raise OnboardingError(409, "The pending commit does not own this publication") from exc
            if observed != owner:
                raise OnboardingError(409, "The pending commit does not own this publication")
        else:
            if self._prior(spec.pdk_id) != plan["prior_config_sha256"]:
                raise OnboardingError(409, "PDK declaration changed after the plan was validated")
            for path in self._legacy_declarations(directory, spec.pdk_id):
                _atomic_json(directory / path.name, _read_json(path))
            _directory(locator.parent, private=True)
            _atomic_json(locator, owner)
            _atomic_json(directory / f"{spec.pdk_id}.json", plan["config"])
        state.update(state="committed", revision=state["revision"] + 1, _receipt=receipt, _committed_at=_now())
        state.pop("_pending_commit")
        self._save(state)
        return receipt

    def commit(self, session_id, revision, plan_sha):
        with self._transaction(session_id) as state:
            if state["state"] == "committed" and plan_sha == state["plan_sha256"]:
                if state["_plan"]["directory"] != str(pdk_config_dir()):
                    raise OnboardingError(409, "Configuration directory differs from the committed plan")
                if not _RUNTIME_PLAN_FIELDS <= state["_plan"].keys():
                    raise OnboardingError(409, _REVALIDATE_SITE)
                return state["_receipt"]
            pending = state.get("_pending_commit")
            if not pending:
                self._revision(state, revision)
            if state["state"] != "validated" or state["plan_sha256"] != plan_sha:
                raise OnboardingError(409, "Commit needs the current validated plan_sha256")
            spec = OnboardingSpec.model_validate(state["spec"])
            approval = state["_plan"]
            directory = self._output_dir(spec)
            if approval["directory"] != str(directory):
                raise OnboardingError(409, "Configuration directory differs from the approved plan")
            _directory(directory)
            with _locked(directory / f".onboarding-{spec.pdk_id}.lock"), _locked(directory / ".onboarding-registry.lock"):
                if pending and pending["directory"] != str(directory):
                    raise OnboardingError(409, "Configuration directory changed during the original commit")
                try:
                    prior = self._prior(spec.pdk_id)
                    self._legacy_declarations(directory, spec.pdk_id)
                except OnboardingError:
                    raise
                except (OSError, ValueError) as exc:
                    raise OnboardingError(409, "Site registry changed after validation") from exc
                if pending and prior == state["config_sha256"] and prior != approval["prior_config_sha256"]:
                    return self._finish_commit(state, directory, recovered=True)
                if revision != state["revision"]:
                    raise OnboardingError(409, "Onboarding revision differs from expected_revision")
                if prior != approval["prior_config_sha256"]:
                    raise OnboardingError(409, "PDK declaration changed after the plan was validated")
                try:
                    candidate = {k: v for k, v in approval["config"].items() if k != "site_admission"}
                    proof = self._proof(spec, candidate, state["inventory"])
                except probe.ProbeUnavailable as exc:
                    raise OnboardingError(503, str(exc)) from exc
                except (KeyError, ValueError, OSError) as exc:
                    raise OnboardingError(409, f"Site evidence drifted: {exc}") from exc
                if (proof["issues"] or any(proof[key] != approval.get(key)
                                          for key in ("config", "host_sha256", "bridge_sha256", "native", "aliases",
                                                      *_RUNTIME_PLAN_FIELDS))
                        or proof["inventory"]["bridge"] != state["inventory"]["bridge"]
                        or proof["matrix"] != state["capability_matrix"]):
                    raise OnboardingError(409, "Site evidence changed after validation")
                receipt = {"pdk_id": spec.pdk_id, "relative_path": f"configs/pdk/{spec.pdk_id}.json",
                           "config_sha256": state["config_sha256"], "admission_sha256": state["admission_sha256"]}
                state.update(inventory=proof["inventory"], capability_matrix=proof["matrix"])
                state["_pending_commit"] = {"directory": str(directory), "receipt": receipt}
                self._save(state)
                return self._finish_commit(state, directory)

    def _import_target(self, state):
        if state["state"] != "committed":
            raise OnboardingError(409, "Commit the site profile before importing")
        if target_profile is None:
            raise OnboardingError(409, "The committed import target has changed")
        try:
            target = target_profile(state["spec"]["pdk_id"])
        except ValueError as exc:
            raise OnboardingError(409, "The committed import target has changed") from exc
        if any(target[key] != state[key] for key in ("config_sha256", "admission_sha256")):
            raise OnboardingError(409, "The committed import target has changed")
        return target

    def _parse_import(self, request, raw, target, health=None):
        preview = getattr(self.topologies, "preview_historical_import", None)
        if callable(preview):
            return preview(request.filename, content=raw, subckt=request.subckt, target=target,
                           contract=request.contract, health_receipt=health)
        if self.topologies is None or not callable(getattr(self.topologies, "import_user_design", None)):
            raise OnboardingError(503, "The historical topology library is unavailable")
        return self.topologies.import_user_design(request.filename, content=raw, pdk=target["pdk_id"],
                                                  subckt=request.subckt, contract=_v1_contract(request.contract))

    def _legacy_graph(self, request, raw, target, parsed):
        if "devices" in parsed.get("topology", {}):
            return parsed["topology"]
        # V2 stores its own normalized graph. The same shared parser exposes the
        # original quantities and terminal connections for sandbox rendering.
        from .topology_library import _json, _netlist, _oa_sheet
        if request.filename.lower().endswith(".json"):
            return _oa_sheet(_json(raw), target["pdk_id"])
        return _netlist(raw.decode("utf-8-sig"), request.subckt, pdk=target["pdk_id"])[1]

    def preview_import(self, session_id, request):
        try:
            raw = request.content_utf8.encode("utf-8")
        except UnicodeError as exc:
            raise OnboardingError(422, "The historical file must be valid UTF-8") from exc
        if len(raw) > _IMPORT_LIMIT:
            raise OnboardingError(413, "Historical file exceeds 16 MiB")
        with self._transaction(session_id) as state:
            target = self._import_target(state)
            parsed = self._parse_import(request, raw, target)
            topology = parsed.get("topology", parsed.get("skeleton", parsed.get("bundle", {}).get("skeleton")))
            if not isinstance(topology, dict) or not _valid_sha(parsed.get("preview_sha256")):
                raise OnboardingError(503, "The topology parser returned an incomplete preview")
            health = {"status": "passed", "verification_tier": "draft", "verification_scope": "structural",
                      "checks": {"parse": "passed"}, "source_sha256": hashlib.sha256(raw).hexdigest()}
            verified = request.verification_tier == "verified"
            if verified:
                graph = self._legacy_graph(request, raw, target, parsed)
                if "receipt_binding" in parsed and request.contract is None:
                    contract = _inverter_contract(graph, target["vdd_v"])
                    if contract is not None:
                        request = request.model_copy(update={"contract": contract})
                        parsed = self._parse_import(request, raw, target)
                health = self._baseline(state, request, target, graph, topology, health["source_sha256"], parsed)
                if callable(getattr(self.topologies, "preview_historical_import", None)):
                    parsed = self._parse_import(request, raw, target, health)
                    topology = parsed.get("topology", parsed.get("skeleton", topology))
                    if not _valid_sha(parsed.get("preview_sha256")):
                        raise OnboardingError(503, "The topology library returned an incomplete verified preview")
            import_id = uuid.uuid4().hex
            directory = _directory(self._session_path(session_id).parent / "imports", private=True)
            owned = directory / import_id
            owned.mkdir(mode=0o700)
            _sync_directory(directory)
            metadata = request.model_dump(exclude={"content_utf8"})
            binding = {"source_sha256": health["source_sha256"], "settings": metadata, "target": target,
                       "library_preview_sha256": parsed["preview_sha256"], "health": health}
            preview_sha = config_digest(binding)
            _atomic_json(owned / "import.json", {"binding": binding, "preview_sha256": preview_sha,
                                                "content_utf8": request.content_utf8})
            return {"import_id": import_id, "preview_sha256": preview_sha, "health": health, "topology": topology}

    def commit_import(self, session_id, request, actor):
        with self._transaction(session_id) as state:
            try:
                path = self._session_path(session_id).parent / "imports" / request.import_id / "import.json"
                record = _read_json(path)
            except FileNotFoundError as exc:
                raise OnboardingError(404, "Unknown historical import") from exc
            if record["preview_sha256"] != request.preview_sha256 or config_digest(record["binding"]) != request.preview_sha256:
                raise OnboardingError(409, "Historical import preview fingerprint differs")
            if "receipt" in record:
                return record["receipt"]
            binding = record["binding"]
            target = self._import_target(state)
            if binding["target"] != target:
                raise OnboardingError(409, "Historical import target drifted")
            raw = record["content_utf8"].encode("utf-8")
            if len(raw) > _IMPORT_LIMIT or hashlib.sha256(raw).hexdigest() != binding["source_sha256"]:
                raise OnboardingError(409, "Historical source drifted")
            source = _ImportPreview(**binding["settings"], content_utf8=record["content_utf8"])
            health = binding["health"]
            verified = source.verification_tier == "verified"
            if verified:
                try:
                    native_admission(self.settings, "spectre", f"{target['pdk_id']}/{target['stack']}")
                except ValueError as exc:
                    raise OnboardingError(409, str(exc)) from exc
                unsigned = {key: value for key, value in health.items() if key != "receipt_sha256"}
                if health.get("receipt_sha256") != canonical_hash(unsigned):
                    raise OnboardingError(409, "Electrical baseline receipt drifted")
            if "approval" not in record:
                record["approval"] = {"actor": actor, "notes": request.notes}
                _atomic_json(path, record)
            approval = record["approval"]
            commit = getattr(self.topologies, "commit_historical_import", None)
            if callable(commit):
                result = commit(binding["library_preview_sha256"], **approval)
                receipt = {key: value for key, value in result.items()
                           if key in {"skeleton_id", "snapshot_id", "verification_tier", "verification_scope"}}
                if (not receipt.get("skeleton_id") or receipt.get("verification_tier") != health["verification_tier"]
                        or receipt.get("verification_scope") != health["verification_scope"]):
                    raise OnboardingError(409, "The topology library did not confirm the expected verification scope")
            else:
                receipt = self._commit_v1(source, raw, target, binding, approval)
            record["receipt"] = receipt
            _atomic_json(path, record)
            return receipt

    def _commit_v1(self, request, raw, target, binding, approval):
        preview = self._parse_import(request, raw, target)
        if preview.get("preview_sha256") != binding["library_preview_sha256"]:
            raise OnboardingError(409, "Historical topology changed after preview")
        health = binding["health"]
        tier, scope = health["verification_tier"], health["verification_scope"]
        provenance = {**preview["provenance"], "preview_sha256": preview["preview_sha256"],
                      "approved_by": approval["actor"], "notes": approval["notes"],
                      "verification_tier": tier, "verification_scope": scope,
                      "admission_sha256": target["admission_sha256"]}
        if tier == "verified":
            provenance["receipt_sha256"] = health["receipt_sha256"]
        # The v1 approval method hardcodes user_verified_import for every preview.
        # Its existing storage primitive records both grades with their own provenance.
        with self.topologies._connect() as db:
            identifier = self.topologies._activate(db, preview["topology"], f"user_{tier}_import", provenance)
        return {"skeleton_id": identifier, "verification_tier": tier, "verification_scope": scope}

    def _baseline(self, state, request, target, graph, topology, source_sha, parsed):
        spec = OnboardingSpec.model_validate(state["spec"])
        key = f"{target['pdk_id']}/{target['stack']}"
        checks = {"connectivity": "unprobed", "erc": "unprobed", "dc": "unprobed", "functional": "unprobed"}
        try:
            host = self._host(spec)
            if not host.get("output_root"):
                raise probe.ProbeUnavailable("No administrator-registered sandbox output_root")
            try:
                native = native_admission(self.settings, "spectre", key)
            except ValueError as exc:
                raise OnboardingError(409, str(exc)) from exc
            if native is None:
                raise probe.ProbeUnavailable("No active site Spectre baseline admission")
            config = state["_plan"]["config"]
            models = config["spectre"]
            entries = models.get("nominal_model_files") or [
                {"model_file": models["model_file"], "section": models["default_section"]}]
            skeleton = parsed.get("skeleton")
            contract = skeleton["contract"] if "receipt_binding" in parsed else request.contract
            if not contract or "tests" not in contract:
                contract = _inverter_contract(graph, target["vdd_v"])
            decks, criteria, test_results = _baseline_decks(request, target, graph, entries, checks, contract)
            evidence = self._host_call(host, _host_historical_dc, (
                host["read_roots"], host["output_root"], native["launcher"], native["launcher_sha256"], decks,
                native["analysis_files"]["dc"], [sorted({row["node"] for row in case["checks"]}) for case in criteria]), timeout=160)
            if unavailable := evidence.get("unavailable"):
                raise probe.ProbeUnavailable(unavailable)
            if error := evidence.get("error"):
                raise _FieldError("dc", error)
            runs = evidence["runs"]
            if len(runs) != len(criteria):
                raise _FieldError("dc", "Expected a completed operating point for each baseline stimulus")
            checks["dc"] = "passed"
            metrics = []
            for run, case in zip(runs, criteria, strict=True):
                for check in case["checks"]:
                    value = run["voltages"].get(check["node"])
                    if type(value) not in (float, int) or not math.isfinite(value) or not measure_limit(value, check["limits"])[0]:
                        raise _FieldError("functional", f"Operating-point voltage failed {case['id']}/{check['id']}")
                    metrics.append({"test_id": case["id"], "metric_id": check["id"], "point": None,
                                    "status": "passed", "value": value, "unit": "V"})
                test_results[case["id"]] = "passed"
            checks["functional"] = "passed"
            try:
                if native_admission(self.settings, "spectre", key) != native:
                    raise ValueError("input_drift")
            except ValueError as exc:
                raise OnboardingError(409, str(exc)) from exc
        except probe.ProbeUnavailable as exc:
            raise OnboardingError(503, str(exc), health={"status": "unavailable", "checks": checks}) from exc
        except _FieldError as exc:
            checks[exc.field] = "failed"
            raise OnboardingError(422, str(exc), health={"status": "failed", "checks": checks,
                                                          "failed_check": exc.field}) from exc
        receipt = {"schema_version": 1, "status": "passed", "verification_tier": "verified",
                   "verification_scope": "electrical_baseline", "source_sha256": source_sha,
                   "graph_sha256": config_digest(topology), "admission_sha256": target["admission_sha256"],
                   "config_sha256": target["config_sha256"], "contract_sha256": canonical_hash(contract),
                   "tb_sha256": config_digest(decks), "checks": checks, "runs": runs,
                   "tool_build": native["build"], "observed_at": _now()}
        binding = parsed.get("receipt_binding")
        if binding is None:
            return {**receipt, "receipt_sha256": canonical_hash(receipt)}
        if (not isinstance(binding, dict) or binding.get("source_sha256") != source_sha
                or any(binding.get(key) != target[key] for key in ("admission_sha256", "config_sha256"))):
            raise OnboardingError(409, "The topology parser returned a different baseline input binding")
        return self._publish_baseline(receipt, binding, key, runs, metrics, test_results)

    def _publish_baseline(self, receipt, binding, target_key, runs, metrics, test_results):
        parent = _directory(self.root / "baselines", private=True)
        proof_id = uuid.uuid4().hex
        root = parent / proof_id
        root.mkdir(mode=0o700)
        _sync_directory(parent)
        path = root / "operating_points.json"
        _atomic_json(path, {"runs": runs, "tb_sha256": receipt["tb_sha256"]})
        raw = path.read_bytes()
        checksum = hashlib.sha256(raw).hexdigest()
        payload = {**receipt, **binding, "source_kind": "onboarding_baseline", "proof_id": proof_id,
                   "target_key": target_key, "execution_status": "succeeded", "verification_status": "passed",
                   "evidence_level": "native", "termination_verified": True, "exit_code": 0,
                   "test_results": {**test_results, **dict.fromkeys(("Connectivity", "ERC", "DC"), "passed")},
                   "artifact_refs": [{"kind": "onboarding_operating_point", "path": path.name,
                                      "sha256": checksum, "bytes": len(raw)}],
                   "achieved_metrics": [{**row, "evidence_sha256": checksum} for row in metrics]}
        signed = {**payload, "receipt_sha256": canonical_hash(payload)}
        _atomic_json(root / "receipt.json", signed)
        return signed


def _v1_contract(contract):
    if not contract or "tests" not in contract:
        return contract
    try:
        return {"checks": [{"id": test["id"], "analysis": test["analysis"],
                            "description": f"Run historical baseline test {test['id']}."} for test in contract["tests"]]}
    except (KeyError, TypeError) as exc:
        raise ValueError("Typed historical contracts require test IDs and analyses") from exc


def _inverter_contract(graph, vdd):
    devices = sorted(graph["devices"], key=lambda row: row["class"])
    if [row["class"] for row in devices] != ["nmos", "pmos"] or vdd is None:
        return None
    nmos, pmos = (row["terminals"] for row in devices)
    io = {pin["net"]: pin["name"] for pin in graph["pins"]}
    if (len(io) != 4 or nmos["G"] != pmos["G"] or nmos["D"] != pmos["D"]
            or set(io) != {nmos["G"], nmos["D"], nmos["S"], pmos["S"]}):
        return None
    return {"tests": [
        {"id": "pin_connectivity", "analysis": "Connectivity"},
        {"id": "supply_bulk", "analysis": "ERC"},
        *[{"id": case_id, "analysis": "DC", "stimuli": {io[nmos["G"]]: {"vdd_fraction": drive}},
           "checks": [{"id": "output_voltage", "selector": io[nmos["D"]], "unit": "V",
                       "limits": {"min": minimum, "max": maximum}}]}
          for case_id, drive, minimum, maximum in (
              ("input_low", 0, 0.8 * vdd, 1.05 * vdd), ("input_high", 1, -0.05 * vdd, 0.2 * vdd))],
    ]}


def _dc_cases(contract, by_name, nodes, supply, ground, vdd):
    if not isinstance(contract, dict) or not isinstance(contract.get("tests"), list):
        raise _FieldError("functional", "Supply a typed DC baseline contract for this topology")
    cases, results, ids = [], {}, set()
    for test in contract["tests"]:
        try:
            test_id = test["id"]
            analysis = test["analysis"].casefold()
            if not isinstance(test_id, str) or not test_id or test_id in ids:
                raise ValueError("Duplicate or invalid test identifier")
            ids.add(test_id)
            if test.get("required") is False or analysis in {"drc", "lvs", "pex", "post-sim"}:
                continue
            if analysis in {"connectivity", "erc"} and not test.get("checks"):
                results[test_id] = "passed"
                continue
            if analysis != "dc" or test.get("sweep"):
                raise _FieldError("functional", f"The baseline runner does not implement required test {test_id}")
            stimulus = {}
            for pin, value in test["stimuli"].items():
                field, amount = next(iter(value.items()))
                if len(value) != 1 or field not in {"vdd_fraction", "absolute_v"} or type(amount) not in (int, float):
                    raise ValueError("Expected a typed voltage")
                voltage = amount * vdd if field == "vdd_fraction" else amount
                net = by_name[pin]
                if not 0 <= voltage <= vdd or net in supply | ground or net in stimulus:
                    raise ValueError("Stimulus outside admitted rails or repeated")
                stimulus[net] = voltage
            checks = []
            for check in test["checks"]:
                net, limits = by_name[check["selector"]], check["limits"]
                if check["unit"] != "V" or net in supply | ground or net in stimulus:
                    raise ValueError("Checks must measure undriven pin voltages")
                limit = {"lower": limits.get("lower", limits.get("min")), "upper": limits.get("upper", limits.get("max")),
                         "lower_closed": limits.get("lower_closed", True), "upper_closed": limits.get("upper_closed", True)}
                validate_limit(limit)
                checks.append({"node": nodes[net], "id": check["id"], "limits": limit})
            if not checks:
                raise ValueError("A DC case needs a measured check")
            cases.append({"id": test_id, "driven": stimulus, "checks": checks})
        except _FieldError:
            raise
        except (AttributeError, KeyError, StopIteration, TypeError, ValueError) as exc:
            raise _FieldError("functional", "Required DC cases need typed pin voltages and finite output limits") from exc
    if not 1 <= len(cases) <= 4:
        raise _FieldError("functional", "A baseline needs one to four DC cases")
    return cases, results


def _baseline_decks(request, target, graph, model_entries, checks, contract):
    """Render only validated device primitives and numeric DC stimuli."""
    from .spectre_guard import netlist_number

    def reject(field, message):
        raise _FieldError(field, message)

    pins, devices, nets = graph["pins"], graph["devices"], graph["nets"]
    if not pins or not devices or len(devices) > 256 or len(nets) > 512:
        reject("connectivity", "Sandbox requires a bounded graph with pins and devices")
    by_name = {pin["name"]: pin["net"] for pin in pins}
    vdd = target["vdd_v"]
    supply = {pin["net"] for pin in pins if pin["role"].lower() in ("supply", "power", "vdd", "positive_supply")
              or pin["name"].lower() in ("vdd", "vdd!", "vcc")}
    ground = {pin["net"] for pin in pins if pin["role"].lower() in ("ground", "vss", "negative_supply")
              or pin["name"].lower() in ("0", "gnd", "gnd!", "vss", "vss!")}
    if (len(by_name) != len(pins) or len(supply) != 1 or len(ground) != 1 or supply == ground
            or any(not nets.get(net, {}).get("connections") for net in by_name.values())
            or any(not row["pins"] and len(row["connections"]) < 2 for row in nets.values())):
        reject("connectivity", "Baseline needs connected pins, distinct supply and ground, and no dangling internal nets")
    checks["connectivity"] = "passed"
    high, low = next(iter(supply)), next(iter(ground))
    node = {name: f"n{index}" for index, name in enumerate(sorted(nets))}
    node[low] = "0"
    if vdd is None:
        reject("erc", "The site has no qualified nominal supply")
    lines = ["simulator lang=spectre"]
    lines.extend(f'include "{entry["model_file"]}" section={entry["section"]}' for entry in model_entries)
    lines.append(f"VDD ({node[high]} 0) vsource dc={vdd:.16g}")
    spice = request.filename.lower().endswith((".sp", ".spi", ".spice", ".cdl"))
    for index, device in enumerate(devices):
        kind, terms = device["class"], device["terminals"]
        rule = target["device_rules"].get(kind)
        if kind not in ("nmos", "pmos") or not rule:
            reject("erc", f"Device {device['name']} has no supported sandbox primitive and role rule")
        model = rule["master"].split("/")[-1]
        master = device["master"]
        choices = (model, rule["master"])
        matches = master.casefold() in {choice.casefold() for choice in choices} if spice else master in choices
        if not matches or not re.fullmatch(r"[A-Za-z_]\w*", model, re.ASCII):
            reject("erc", f"Device {device['name']} does not use the approved {kind} master")
        if set(terms) != {"D", "G", "S", "B"} or terms["B"] != (low if kind == "nmos" else high):
            reject("erc", f"Device {device['name']} has an unsupported terminal or bulk connection")
        if any(terms[port] not in node for port in ("D", "G", "S", "B")):
            reject("connectivity", f"Device {device['name']} refers to an undeclared net")
        params = {key.lower(): value for key, value in device["parameters"].items()}
        if params.keys() - {"w", "wf", "wfg", "l", "nf", "fingers", "m", "multi", "simm"}:
            reject("erc", f"Device {device['name']} has parameters that need native netlisting readback")
        try:
            values = {key: float(netlist_number(str(value), spice=spice)) for key, value in params.items()}
            nf = values.get("fingers", values.get("nf", 1))
            multiplicity = values.get("simm", values.get("multi", values.get("m", 1)))
            oa = request.filename.lower().endswith(".json")
            cdf = target.get("cdf") if isinstance(target.get("cdf"), dict) else {}
            if not cdf and target.get("pdk_id"):
                try:
                    from .pdk_profile import load_pdk_profile
                    raw_cdf = getattr(load_pdk_profile(target["pdk_id"]), "raw", {}).get("cdf")
                    if isinstance(raw_cdf, dict):
                        cdf = raw_cdf
                except Exception:
                    cdf = {}
            per_finger = oa and cdf.get("width_mode") == "per_finger"
            w = values.get("wfg", values.get("w", 0) / (1 if per_finger else nf))
            length = values["l"]
            if (not all(math.isfinite(value) for value in values.values())
                    or any(values[key] != nf for key in ("nf", "fingers") if key in values)
                    or any(values[key] != multiplicity for key in ("m", "multi", "simm") if key in values)
                    or not (1 <= nf <= rule["max_fingers"] and int(nf) == nf)
                    or not (1 <= multiplicity <= 256 and int(multiplicity) == multiplicity)
                    or not rule["min_l_m"] <= length <= rule["max_l_m"]
                    or not rule["min_w_m"] <= w <= rule["max_w_m"]
                    or ("wf" in values and not math.isclose(values["wf"], w * nf))
                    or ("wfg" in values and "w" in values and not math.isclose(values["w"], w if per_finger else w * nf))
                    or any(not math.isclose(value / step, round(value / step), abs_tol=1e-7)
                           for value, step in ((w, rule["w_grid_m"]), (length, rule["l_grid_m"])))):
                raise ValueError("Dimensions do not fit the target rules")
        except (ArithmeticError, KeyError, ValueError):
            reject("erc", f"Device {device['name']} has unbound or out-of-range dimensions")
        connections = " ".join(node[terms[port]] for port in ("D", "G", "S", "B"))
        lines.append(f"M{index} ({connections}) {model} w={w * nf:.16g} l={length:.16g} nf={int(nf)} m={int(multiplicity)}")
    checks["erc"] = "passed"
    cases, results = _dc_cases(contract, by_name, node, supply, ground, vdd)
    decks = []
    for case in cases:
        driven = case["driven"]
        if any(pin["direction"] == "input" and pin["net"] not in driven.keys() | supply | ground for pin in pins):
            reject("functional", "Each DC case must drive every declared input")
        probes = sorted({row["node"] for row in case["checks"]})
        bias = [f"V{index} ({node[name]} 0) vsource dc={voltage:.16g}"
                for index, (name, voltage) in enumerate(sorted(driven.items()))]
        decks.append("\n".join([*lines, *bias, "save " + " ".join(probes), "dcOp dc", ""]))
    return decks, cases, results


def _host_historical_dc(roots, output_root, launcher, launcher_sha256, decks, analysis_file, signal_names):
    """Run only the regenerated benches in a private, bounded directory on the qualified host."""
    import hashlib
    import math
    import os
    from pathlib import Path
    import re
    import resource
    import signal
    import subprocess
    import tempfile

    def limits():
        resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (35, 35))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    try:
        output = Path(output_root).resolve(strict=True)
        roots = tuple(Path(root).resolve(strict=True) for root in roots)
        if any(output.is_relative_to(root) or root.is_relative_to(output) for root in roots) or not output.is_dir():
            raise ValueError("Baseline scratch must be separate from all approved input roots")
        binary = Path(launcher).resolve(strict=True)
        if not any(binary.is_relative_to(root) for root in roots):
            raise ValueError("Baseline launcher escaped the approved roots")
        with binary.open("rb") as stream:
            checksum = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
        if checksum.hexdigest() != launcher_sha256:
            raise ValueError("Baseline launcher changed before execution")
        results = []
        with tempfile.TemporaryDirectory(prefix="edastack-baseline-", dir=output) as sandbox:
            for index, (deck, requested) in enumerate(zip(decks, signal_names)):
                work = Path(sandbox) / str(index)
                work.mkdir(mode=0o700)
                (work / "dut.scs").write_text(deck, encoding="utf-8")
                with (work / "stdout.log").open("wb") as log:
                    child = subprocess.Popen([launcher, "-64", "dut.scs", "+mt=1", "+lqtimeout", "10",
                                              "-format", "psfascii", "-raw", "result.raw", "+log", "spectre.log"],
                                             cwd=work, env=dict(os.environ, TMPDIR=str(work), OMP_NUM_THREADS="1",
                                                                OPENBLAS_NUM_THREADS="1"),
                                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                             preexec_fn=limits)
                    try:
                        code = child.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        os.killpg(child.pid, signal.SIGKILL)
                        child.wait()
                        raise ValueError(f"Spectre DC case {index + 1} timed out")
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    else:
                        raise ValueError(f"Spectre DC case {index + 1} left child processes")
                native_log = work / "spectre.log"
                result = work / "result.raw" / analysis_file
                for file in (native_log, result):
                    if (file.resolve() != file or not file.is_file() or file.stat().st_size > 4 * 1024 * 1024):
                        raise ValueError(f"Spectre DC case {index + 1} has missing or oversized native evidence")
                log = native_log.read_bytes()
                complete = re.search(rb"(?i)\bspectre\b.*\bcompletes?\b.*\b0 errors?\b", log)
                fatal = re.search(rb"(?im)^\s*(?:ERROR|FATAL)\s*[:(]|failed to converge|analysis aborted", log)
                if code != 0 or fatal or not complete:
                    raise ValueError(f"Spectre DC case {index + 1} failed (exit {code})")
                result_data = result.read_bytes()
                active, values = False, {}
                for line in result_data.decode("utf-8").splitlines():
                    if line.strip() == "VALUE":
                        active = True
                    elif line.strip() == "END":
                        break
                    elif active:
                        match = re.fullmatch(r'\s*"([^"]+)"\s+(?:"V"\s+)?([+\-\d.eE]+)\s*', line)
                        if match and match[1] in requested:
                            if match[1] in values or not math.isfinite(float(match[2])):
                                raise ValueError("Spectre operating point contains ambiguous voltages")
                            values[match[1]] = float(match[2])
                if set(values) != set(requested):
                    raise ValueError(f"Spectre DC case {index + 1} did not publish the requested operating-point voltages")
                results.append({"exit_code": code, "termination_verified": True, "voltages": values,
                                "log_sha256": hashlib.sha256(log).hexdigest(),
                                "psf_sha256": hashlib.sha256(result_data).hexdigest()})
    except OSError as exc:
        return {"unavailable": str(exc)}
    except ValueError as exc:
        return {"error": str(exc)}
    return {"runs": results}


def _registry():
    from .pdk_registry import load_pdk_registry

    directory = pdk_config_dir()
    if not any(directory.glob("*.json")):
        return {}
    return load_pdk_registry(directory)


def _admission_state(settings, config, directory=None):
    admission = config["site_admission"]
    service = OnboardingService(settings)
    directory = pdk_config_dir(directory)
    locator = _read_json(service._admission_locator(admission["admission_sha256"], directory))
    state = service._load(locator["id"])
    if ((state["state"] != "committed" and not state.get("_pending_commit"))
            or state["config_sha256"] != config["config_sha256"]
            or locator["config_sha256"] != config["config_sha256"]
            or state["_plan"]["directory"] != str(directory)
            or state["admission_sha256"] != admission["admission_sha256"]
            or state["_plan"]["config"] != {key: value for key, value in config.items() if key != "config_sha256"}):
        raise ValueError("input_drift")
    if not _RUNTIME_PLAN_FIELDS <= state["_plan"].keys():
        raise _SiteRevalidationRequired()
    return state


def _active_site_host(settings, config, state):
    """Bind a committed declaration to this process's configured execution route."""
    admission = config["site_admission"]
    service = OnboardingService(settings)
    spec = OnboardingSpec.model_validate(state["spec"])
    host = service._host(spec)
    expected_alias = (
        getattr(settings, "effective_host_id", settings.ssh_alias) == "local"
        or settings.ssh_alias in ("localhost", "local")
        if host["kind"] == "local"
        else host["ssh_alias"] == settings.ssh_alias
    )
    plan = state["_plan"]
    profile_matches = (
        settings.onboarding_host_profile == admission["host_profile"]
        or (admission["host_profile"] == "local" and not settings.onboarding_host_profiles
            and getattr(settings, "resolved_deployment_mode", "ssh") == "local")
    )
    if (not profile_matches or not expected_alias
            or settings.virtuoso_bridge_profile != admission["bridge_profile"]
            or settings.execution_backend not in ("local", "local_ssh")
            or config_digest(host) != plan["host_sha256"]
            or config_digest(service._bridge(spec)) != plan["bridge_sha256"]):
        raise ValueError("input_drift")
    return host


def _expected_fingerprint(state):
    plan = state["_plan"]
    return {"inputs": plan["config"]["site_admission"]["inputs"], "aliases": plan["aliases"],
            **{key: plan[key] for key in ("symlinks", "machine_sha256", "resolved_pdk_roots")}}


def calibre_admission(config, mode, directory, *, settings=None, worker_dir=None):
    """Return the execution preflight for a registered DRC or LVS run."""
    if "site_admission" not in config:
        return None
    if mode not in ("drc", "lvs"):
        raise ValueError("Use eda_pex_dspf for extraction on an onboarded site")
    admission = config["site_admission"]
    if admission["scope"] != "analog_pv":
        raise ValueError("Site admission does not cover physical verification")
    try:
        if worker_dir is None:
            state = _admission_state(settings, config, directory)
            _active_site_host(settings, config, state)
        else:
            # The attached worker runs in <data_dir>/runs/<run>/<job>/virtuoso-<id>.
            worker_dir = worker_dir.resolve(strict=True)
            runs = worker_dir.parents[2]
            if runs.name != "runs":
                raise ValueError("input_drift")
            state = _admission_state(SimpleNamespace(data_dir=runs.parent), config, directory)
            bridge = state["inventory"]["bridge"]
            recorded = bridge["identity"]
            endpoint = _read_json(worker_dir / "endpoint.json")
            if (bridge["mode"] != "attached" or not recorded.get("target")
                    or any(endpoint.get(key) != recorded.get(key) for key in ("profile", "mode", "target"))):
                raise ValueError("input_drift")
        plan = state["_plan"]
        if not plan["native"].get("pex"):
            raise ValueError("input_drift")
        deck = config["pv"][mode]["deck"]
        return {"arguments": [plan["read_roots"], plan["requests"], plan["oa_check"], plan["pdk_roots"]],
                "sha256": config_digest(_expected_fingerprint(state)),
                "machine_sha256": plan["machine_sha256"],
                "binding_sha256": config_digest([plan["host_sha256"], plan["bridge_sha256"]]),
                "deck_sha256": plan["aliases"][f"pv.{mode}.deck"][deck]}
    except _SiteRevalidationRequired:
        raise
    except (AttributeError, IndexError, OSError, TypeError, KeyError, ValueError) as exc:
        raise ValueError("input_drift") from exc


def native_admission_keys(kind, *, key=None):
    try:
        registry = _registry()
    except (OSError, ValueError) as exc:
        raise ValueError("input_drift") from exc
    if key is not None:
        config = registry.get(str(key).split("/", 1)[0], {})
        # Mark admitted PDKs present to fence legacy fallback even for the wrong stack.
        return (key,) if "site_admission" in config else ()
    keys = []
    for pdk_id, config in registry.items():
        if admission := config.get("site_admission"):
            prefix = f"{pdk_id}/{admission['stack']}"
            if kind == "spectre":
                keys.append(prefix)
            elif admission["scope"] == "analog_pv":
                dspf = config["dspf"]
                keys.extend(f"{prefix}/{corner}/{mode}" for corner in dspf["rc_corners"] for mode in dspf["modes"])
    return keys


def native_admission(settings, kind, key, *, recheck=True):
    parts = str(key).split("/")
    try:
        config = _registry().get(parts[0], {})
    except (OSError, ValueError) as exc:
        raise ValueError("input_drift") from exc
    if "site_admission" not in config:
        return None
    admission = config["site_admission"]
    if (len(parts) != (2 if kind == "spectre" else 4) or parts[1] != admission["stack"]
            or kind == "pex" and admission["scope"] != "analog_pv"):
        raise ValueError("Site admission does not cover the requested stack or scope")
    try:
        state = _admission_state(settings, config)
        host = _active_site_host(settings, config, state)
        plan = state["_plan"]
        expected = _expected_fingerprint(state)
        if recheck:
            checked = OnboardingService._host_call(host, probe._host_fingerprint,
                                                   (host["read_roots"], plan["requests"], plan["oa_check"],
                                                    host["pdk_roots"]))
            if any(checked.get(key) != value for key, value in expected.items()):
                raise ValueError("input_drift")
        result = plan["native"][kind]
        if kind == "pex":
            result = result["/".join(parts[2:])]
        result = {**result, "admission_sha256": admission["admission_sha256"]}
        if kind == "spectre":
            launch = result["launcher"]
            result.update(launcher_sha256=plan["aliases"]["tool.spectre"][launch], machine_sha256=plan["machine_sha256"])
            result["tool_pins"] = {
                name: [{"path": path, "sha256": sha, "target": plan["symlinks"].get(role, {}).get(path, path)}
                       for role in (f"tool.{name}", f"tool.{name}.dependency")
                       for path, sha in sorted(plan["aliases"].get(role, {}).items())]
                for name in ("spectre", "spfchecker")
            }
            targets = {name: name for name in result["models"]}
            for role, links in plan["symlinks"].items():
                if role.startswith("spectre.model:"):
                    targets.update(links)
            result["model_targets"] = targets
            result["model_roots"] = sorted({*plan["resolved_pdk_roots"], *(str(PurePosixPath(path).parent)
                                                                        for path in targets)})
            if checker := config.get("dspf"):
                result["checker_path"] = checker["spfchecker"]
        return result
    except _SiteRevalidationRequired:
        raise
    except (AttributeError, OSError, KeyError, ValueError, probe.ProbeUnavailable) as exc:
        raise ValueError("input_drift") from exc


recommend_deployment_mode = probe.recommend_deployment_mode


def read_site_status(settings):
    """Project the recorded site receipt for the dashboard without probing installations."""
    profiles, latest = [], None
    try:
        registry, registry_status = _registry(), "unprobed"
    except (OSError, ValueError):
        registry, registry_status = {}, "unavailable"
    for pdk_id, config in registry.items():
        row = {"pdk_id": pdk_id, "stack": config["default_metal_stack"], "config_sha256": config["config_sha256"],
               "oa_tech_lib": config["oa_tech_lib"], "model_section": config["spectre"]["default_section"],
               "status": "unprobed", "admission_sha256": None, "scope": None, "checked_at": None}
        if admission := config.get("site_admission"):
            row.update(admission_sha256=admission["admission_sha256"], scope=admission["scope"], status="unavailable",
                       site_id=admission["site_id"], host_profile=admission["host_profile"],
                       bridge_profile=admission["bridge_profile"])
            try:
                state = _admission_state(settings, config)
            except _SiteRevalidationRequired:
                row["reason"] = _REVALIDATE_SITE
            except (KeyError, OSError, ValueError):
                pass
            else:
                row.update(status="admitted", checked_at=state["inventory"]["checked_at"])
                if latest is None or row["checked_at"] > latest["inventory"]["checked_at"]:
                    latest = state
        profiles.append(row)
    inventory = latest["inventory"] if latest else {}
    matrix = latest["capability_matrix"] if latest else probe.capability_profile(root=settings.root)
    status = matrix["probe_status"]
    bridge = {"profile": None, "probe_status": status, "identity": None, **inventory.get("bridge", {}),
              "status": status, "version": matrix["version"], "checked_at": inventory.get("checked_at")}
    if latest:
        host = settings.onboarding_host_profiles.get(latest["spec"]["host_profile"], {})
        bridge["host"] = host.get("ssh_alias") or latest["spec"]["host_profile"]
    capabilities = matrix["capabilities"]
    if status == "unprobed":
        qualified_pv = capabilities["physical_verification_calibre"]["status"] == "native_full"
        independent = {"physical_verification_calibre", "in_design_ead"} if qualified_pv else set()
        capabilities = {name: route if name in independent else {**route, "status": "unprobed"}
                        for name, route in capabilities.items()}
    design_dm = inventory.get("design_dm")
    if design_dm is None:
        try:
            design_dm = probe.design_dm_probe([str(settings.root)])
        except (OSError, ValueError):
            design_dm = {"selected_backend": "git_lightweight", "backend": "git_lightweight",
                         "sos_detected": False,
                         "guidance": "Using git_lightweight external snapshot mode; SOS will auto-attach when installed."}
    return {"profiles": profiles, "tools": inventory.get("tools", {}), "bridge": bridge,
            "design_dm": design_dm,
            "capabilities": capabilities, "symbols": matrix["symbols"],
            "freshness": {"status": "recorded" if latest else registry_status,
                          "source": "onboarding_receipt" if latest else "registry_declarations",
                          "checked_at": inventory.get("checked_at")}}


def create_router(settings, topologies):
    from fastapi import APIRouter, HTTPException, Request
    from starlette.concurrency import run_in_threadpool

    service = OnboardingService(settings, topologies)
    router = APIRouter(prefix="/api/onboarding/sessions")

    def response(function, *args):
        try:
            return function(*args)
        except OnboardingError as exc:
            raise HTTPException(exc.status, detail=exc.detail) from exc
        except ValueError as exc:
            raise HTTPException(getattr(exc, "status_code", 422), detail={"message": str(exc)}) from exc
        except OSError as exc:
            raise HTTPException(503, detail={"message": "The onboarding store is unavailable"}) from exc

    async def import_body(request):
        limit = _IMPORT_LIMIT + 64 * 1024
        length = request.headers.get("content-length", "")
        if length.isascii() and length.isdecimal() and (len(length) > 12 or int(length) > limit):
            raise HTTPException(413, detail={"message": "Historical upload exceeds its byte budget"})
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > limit:
                raise HTTPException(413, detail={"message": "Historical upload exceeds its byte budget"})
            data.extend(chunk)
        try:
            return _ImportPreview.model_validate_json(bytes(data))
        except ValidationError as exc:
            fields = [error["loc"] for error in exc.errors(include_input=False)]
            raise HTTPException(422, detail={"message": "Invalid historical import request", "fields": fields}) from exc

    @router.post("", status_code=201, response_model=OnboardingSession)
    def create(body: OnboardingSpec):
        return response(service.create, body)

    @router.get("/{session_id}", response_model=OnboardingSession)
    def read(session_id: str):
        return response(service.get, session_id)

    @router.post("/{session_id}/scan", response_model=OnboardingSession)
    def scan(session_id: str, body: _Revision):
        return response(service.scan, session_id, body.expected_revision)

    @router.put("/{session_id}/profile", response_model=OnboardingSession)
    def profile(session_id: str, body: _Update):
        return response(service.update_profile, session_id, body.expected_revision, body.config)

    @router.post("/{session_id}/validate", response_model=OnboardingSession)
    def validate(session_id: str, body: _Revision):
        return response(service.validate, session_id, body.expected_revision)

    @router.post("/{session_id}/commit")
    def commit(session_id: str, body: _Commit):
        return response(service.commit, session_id, body.expected_revision, body.plan_sha256)

    @router.post("/{session_id}/imports/preview")
    async def import_preview(session_id: str, request: Request):
        body = await import_body(request)
        return await run_in_threadpool(response, service.preview_import, session_id, body)

    @router.post("/{session_id}/imports/commit")
    def import_commit(session_id: str, body: _ImportCommit, request: Request):
        actor = getattr(request.state, "actor", "onboarding")
        return response(service.commit_import, session_id, body, actor)

    return router
