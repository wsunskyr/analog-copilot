"""Pure deterministic stage-control and skill-catalog FastAPI router."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import tempfile
import time

from fastapi import APIRouter, HTTPException, Request
from jsonschema import ValidationError

from .skill_registry import SkillError, SkillRegistry
from .stage_contracts import ControlPrincipal
from .stages import StageComposer


def _configured_stage_control_key(settings):
    path = os.environ.get("EDA_STAGE_CONTROL_KEY_FILE") or getattr(settings, "stage_control_key_file", None)
    key = os.environ.get("EDA_STAGE_CONTROL_KEY") or getattr(settings, "stage_control_key", "")
    return path, key


def _read_stage_control_key(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.geteuid() or not 0 < info.st_size <= 4096):
            raise ValueError("Invalid stage key file")
        key = stream.read(4096).strip()
        if not key:
            raise ValueError("Invalid stage key file")
        return key


def _bootstrap_stage_control_key(path):
    try:
        _read_stage_control_key(path)
        return
    except FileNotFoundError:
        pass
    fd, pending = tempfile.mkstemp(prefix=".stage-control.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(secrets.token_hex(32).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # Publish the complete key without overwriting a concurrent creator's file.
            os.link(pending, path, follow_symlinks=False)
        except FileExistsError:
            pass
    finally:
        os.unlink(pending)
    _read_stage_control_key(path)


def _stage_control_key(settings):
    path, key = _configured_stage_control_key(settings)
    if path:
        return _read_stage_control_key(path)
    return key.encode() if isinstance(key, str) else key


def _configure_defaults(settings):
    from .post_sim import builtin_spectre_admissions

    # The stage composer also needs the model fingerprints to freeze the pre-sim inputs.
    for profile, site in builtin_spectre_admissions(settings).items():
        settings.native_spectre_admissions.setdefault(profile, site)
    local_defaults = (
        os.environ.get("EDASTACK_LOCAL_DEFAULTS") == "1"
        or os.environ.get("ANALOG_COPILOT_LOCAL_DEFAULTS") == "1"
    )
    if local_defaults:
        from .managed_bootstrap import configure_managed_defaults

        configure_managed_defaults(settings)
    host = os.environ.get("ANALOG_COPILOT_HOST") or os.environ.get("EDASTACK_HOST", "127.0.0.1")
    if host != "127.0.0.1":
        return
    if not local_defaults:
        try:
            if settings.data_dir != (settings.root / ".runtime").resolve():
                return
        except (OSError, RuntimeError):
            return
    if "EDA_STAGE_CONTROL_KEY_FILE" not in os.environ and not any(_configured_stage_control_key(settings)):
        path = settings.data_dir / "stage-control.key"
        _bootstrap_stage_control_key(path)
        settings.stage_control_key_file = path


def _verify_stage_request(request, raw, settings, state):
    timestamp = request.headers.get("X-EDA-Stage-Time", "")
    nonce = request.headers.get("X-EDA-Stage-Nonce", "")
    signature = request.headers.get("X-EDA-Stage-Signature", "")
    now = time.time()
    if (not re.fullmatch(r"[0-9]{1,12}", timestamp) or abs(now - int(timestamp)) > 60
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", nonce)
            or not re.fullmatch(r"[0-9a-f]{64}", signature)):
        raise HTTPException(401, "Invalid stage control signature")
    try:
        key = _stage_control_key(settings)
    except (OSError, ValueError):
        key = None
    if not key:
        raise HTTPException(401, "Stage control authentication is unavailable")
    message = "\n".join((request.method, request.url.path, timestamp, nonce, hashlib.sha256(raw).hexdigest()))
    if not hmac.compare_digest(hmac.new(key, message.encode(), "sha256").hexdigest(), signature):
        raise HTTPException(401, "Invalid stage control signature")
    try:
        with state.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS stage_control_nonces (nonce TEXT PRIMARY KEY, expires REAL)")
            db.execute("DELETE FROM stage_control_nonces WHERE expires <= ?", (now,))
            db.execute("INSERT INTO stage_control_nonces VALUES (?, ?)", (nonce, now + 120))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(401, "Stage control nonce was already used") from exc
    return ControlPrincipal("stage-control", now, nonce)


def build_router(settings, engine, *, skills=None):
    """Mount deterministic stage-control and skill-catalog routes."""
    skill_registry = skills or SkillRegistry([settings.root / "skills"])
    router = APIRouter()
    composer = engine.stage_composer or StageComposer(settings, engine)
    engine.stage_composer = composer

    def guarded(action):
        try:
            return action()
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, SkillError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(422, exc.message) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/api/stage-sessions/{session_id}")
    def stage_session(session_id: str):
        return guarded(lambda: composer.resolve_session(session_id))

    async def stage_question(request, action):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 16384:
                raise HTTPException(413, "Stage control request is too large")
            raw.extend(chunk)
        caller = await asyncio.to_thread(_verify_stage_request, request, raw, settings, engine.state)
        return await asyncio.to_thread(guarded, lambda: action(json.loads(raw), caller=caller))

    @router.post("/api/stage-questions/bind")
    async def bind_stage_question(request: Request):
        return await stage_question(request, composer.bind_question)

    @router.post("/api/stage-questions/answer")
    async def answer_stage_question(request: Request):
        return await stage_question(request, composer.answer)

    @router.get("/api/skills")
    def list_skills():
        return skill_registry.catalog()

    @router.post("/api/skills/refresh")
    def refresh_skills():
        return guarded(skill_registry.refresh)

    @router.get("/api/skills/{name}")
    def get_skill(name: str):
        return guarded(lambda: {"skills": skill_registry.load(name)})

    return router
