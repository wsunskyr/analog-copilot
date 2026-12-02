"""Metadata discovery, lazy skill bodies and hash-invalidated dependency composition.

Skills are instructions/data, not executable plugins. This registry never imports
Python or executes scripts from a skill. Tool grants stay with the runtime caller.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import hashlib
import os
from pathlib import Path
import re
import threading

import yaml


class SkillError(ValueError):
    pass


_STAGE_RE = re.compile(r"[a-z0-9]+(?:[_-][a-z0-9]+)*")


@dataclass(frozen=True)
class SkillSpec:
    name: str
    description: str
    path: str
    fingerprint: str
    dependencies: tuple[str, ...] = ()
    required_tools: tuple[str, ...] = ()
    preferred: bool = False
    examples: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    stage: str = "general"

    def public(self):
        value = asdict(self)
        value.pop("path")
        return value


def default_skill_roots(
    root: str | Path,
    *,
    include_user_overrides: bool = True,
    existing_only: bool = False,
) -> list[Path]:
    """Return layered skill roots: project override -> user override -> repo skills.

    Candidate override directories are included even if they do not exist yet so
    runtime hot-reload discovers skills added after server startup.
    """
    resolved_root = Path(root).expanduser().resolve()
    roots: list[Path] = []
    if include_user_overrides:
        proj_override = (resolved_root / ".analog-copilot" / "skills").resolve()
        if not proj_override.is_symlink() and (not existing_only or proj_override.is_dir()):
            roots.append(proj_override)
        env_home = os.environ.get("ANALOG_COPILOT_HOME")
        user_home = Path(env_home).expanduser().resolve() if env_home else (Path.home() / ".analog-copilot").resolve()
        user_override = (user_home / "skills").resolve()
        if (
            not user_override.is_symlink()
            and user_override != proj_override
            and (not existing_only or user_override.is_dir())
        ):
            roots.append(user_override)
    repo_skills = (resolved_root / "skills").resolve()
    if repo_skills not in roots:
        roots.append(repo_skills)
    return roots


class SkillRegistry:
    def __init__(
        self,
        roots,
        *,
        max_skill_bytes=256000,
        max_skills=512,
        allow_override=False,
        roots_provider=None,
    ):
        self._roots_provider = roots_provider
        self.roots = tuple(Path(root).resolve() for root in roots)
        self.max_skill_bytes, self.max_skills = max_skill_bytes, max_skills
        self.allow_override = bool(allow_override)
        self._lock = threading.RLock()
        self._specs: dict[str, SkillSpec] = {}
        self._bodies: dict[tuple[str, str], str] = {}
        self.warnings: list[dict[str, str]] = []
        self.generation = 0
        self._snapshot_stamp: tuple | None = None
        self.refresh()

    def enable_dynamic_overrides(self, root: str | Path) -> "SkillRegistry":
        """Attach dynamic layered override discovery (project -> user -> repo)."""
        resolved_root = Path(root).expanduser().resolve()
        with self._lock:
            self._roots_provider = lambda: default_skill_roots(resolved_root, include_user_overrides=True)
            self.allow_override = True
            self._snapshot_stamp = None
        return self

    def _effective_roots(self) -> tuple[Path, ...]:
        if self._roots_provider is not None:
            return tuple(Path(root).resolve() for root in self._roots_provider())
        return self.roots

    @staticmethod
    def _compute_stamp(roots: tuple[Path, ...]) -> tuple:
        """Compute a fast directory/file snapshot across candidate skill roots."""
        stamp: list = []
        for root in roots:
            if not root.exists():
                stamp.append((str(root), False))
                continue
            if root.is_symlink() or not root.is_dir():
                try:
                    st = os.lstat(root)
                    stamp.append((str(root), "non_dir", st.st_ino, st.st_ctime_ns, st.st_mtime_ns))
                except OSError:
                    stamp.append((str(root), "non_dir"))
                continue
            stamp.append((str(root), True))
            for directory, folders, filenames in os.walk(root, followlinks=False):
                safe_folders = []
                for folder in sorted(folders):
                    candidate = Path(directory) / folder
                    if candidate.is_symlink():
                        try:
                            st = os.lstat(candidate)
                            stamp.append(("symlink", str(candidate), st.st_ino, st.st_ctime_ns))
                        except OSError:
                            stamp.append(("symlink", str(candidate)))
                        continue
                    if not folder.startswith(".") and folder not in ("node_modules", "__pycache__"):
                        safe_folders.append(folder)
                folders[:] = safe_folders
                try:
                    dstat = os.lstat(directory)
                    stamp.append(("dir", directory, dstat.st_ino, dstat.st_ctime_ns, dstat.st_mtime_ns))
                except OSError:
                    stamp.append(("dir", directory))
                if "SKILL.md" in filenames:
                    skill_file = os.path.join(directory, "SKILL.md")
                    try:
                        fstat = os.lstat(skill_file)
                        stamp.append(("file", skill_file, fstat.st_ino, fstat.st_ctime_ns, fstat.st_mtime_ns, fstat.st_size))
                    except OSError:
                        stamp.append(("file", skill_file))
        return tuple(stamp)

    def refresh_if_changed(self):
        """Refresh the catalog only when roots or SKILL.md files changed on disk."""
        with self._lock:
            effective = self._effective_roots()
            stamp = self._compute_stamp(effective)
            if effective != self.roots or stamp != self._snapshot_stamp:
                self.roots = effective
                return self.refresh()
            return self.catalog(refresh=False)

    def _read(self, path):
        if path.is_symlink() or not any(path.resolve().is_relative_to(root) for root in self.roots):
            raise SkillError("Skill path escaped its configured roots")
        with path.open("rb") as stream:
            data = stream.read(self.max_skill_bytes + 1)
        if len(data) > self.max_skill_bytes:
            raise SkillError("Skill exceeds its byte limit: " + path.parent.name)
        try:
            return data, data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SkillError("Skills must be UTF-8") from exc

    @staticmethod
    def _frontmatter(text):
        lines = text.splitlines(keepends=True)
        if not lines or lines[0].strip() != "---":
            raise SkillError("Skill requires YAML frontmatter")
        end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
        if end is None or end > 200:
            raise SkillError("Missing or oversized skill frontmatter")
        try:
            meta = yaml.safe_load("".join(lines[1:end]))
        except yaml.YAMLError as exc:
            raise SkillError("Invalid skill YAML") from exc
        if not isinstance(meta, dict):
            raise SkillError("Skill metadata must be an object")
        return meta, "".join(lines[end + 1:]).lstrip("\n")

    @staticmethod
    def _names(value, field):
        if value is None:
            return ()
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise SkillError(field + " must be a list of names")
        if len(set(value)) != len(value):
            raise SkillError("Duplicate " + field)
        return tuple(value)

    @staticmethod
    def _resolve(specs, names):
        ordered, active, done = [], set(), set()

        def visit(name):
            if name not in specs:
                raise SkillError("Missing skill dependency: " + name)
            if name in active:
                raise SkillError("Cyclic skill dependency at " + name)
            if name in done:
                return
            active.add(name)
            for dep in specs[name].dependencies:
                visit(dep)
            active.remove(name)
            done.add(name)
            ordered.append(name)

        for name in names:
            visit(name)
        return ordered

    def refresh(self):
        """Build and validate a replacement catalog before publishing it atomically."""
        effective_roots = self._effective_roots()
        self.roots = effective_roots
        specs: dict[str, SkillSpec] = {}
        spec_roots: dict[str, Path] = {}
        fallbacks: dict[str, list[tuple[Path, SkillSpec]]] = {}
        warnings: list[dict[str, str]] = []
        primary_root = self.roots[-1] if self.roots else None
        isolate_overrides = self.allow_override and len(self.roots) > 1

        for root in self.roots:
            if not root.exists():
                continue
            is_override_root = isolate_overrides and root != primary_root
            # Nested product collections keep their original grouping. Do not
            # follow links at any depth or scan generated/hidden dependency trees.
            paths = []
            for directory, folders, filenames in os.walk(root, followlinks=False):
                safe_folders = []
                for folder in sorted(folders):
                    candidate = Path(directory) / folder
                    if candidate.is_symlink():
                        if is_override_root:
                            warnings.append({
                                "root": str(root),
                                "path": str(candidate),
                                "skill": folder,
                                "error": "Symlink skill directories are not admitted",
                            })
                            continue
                        raise SkillError("Symlink skill directories are not admitted")
                    if not folder.startswith(".") and folder not in ("node_modules", "__pycache__"):
                        safe_folders.append(folder)
                folders[:] = safe_folders
                if "SKILL.md" in filenames:
                    paths.append(Path(directory) / "SKILL.md")
            seen_in_root: set[str] = set()
            for path in sorted(paths):
                try:
                    if len(specs) >= self.max_skills:
                        raise SkillError("Skill catalog exceeds the configured limit")
                    if path.parent.is_symlink():
                        raise SkillError("Symlink skill directories are not admitted")
                    raw, text = self._read(path)
                    meta, _ = self._frontmatter(text)
                    name, description = meta.get("name"), meta.get("description")
                    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or name != path.parent.name:
                        raise SkillError("Skill name must match its directory and use lower-case hyphenated words")
                    if not isinstance(description, str) or not 1 <= len(description.strip()) <= 4000:
                        raise SkillError("Skill needs a bounded nonempty description")
                    if name in seen_in_root:
                        raise SkillError("Duplicate skill name across configured roots: " + name)
                    seen_in_root.add(name)
                    preferred, examples = meta.get("preferred", False), meta.get("examples") or []
                    if not isinstance(preferred, bool):
                        raise SkillError("preferred must be true or false")
                    if (not isinstance(examples, list) or len(examples) > 10
                            or not all(isinstance(item, str) and 0 < len(item) <= 500 for item in examples)):
                        raise SkillError("examples must be at most 10 example requests of up to 500 characters")
                    metadata = meta.get("metadata") or {}
                    if not isinstance(metadata, dict):
                        raise SkillError("metadata must be an object")
                    raw_stage = meta.get("stage") if meta.get("stage") is not None else metadata.get("stage", "general")
                    if not isinstance(raw_stage, str):
                        raise SkillError("Skill stage must be a clean lower-case identifier")
                    stage = raw_stage.strip()
                    if not 1 <= len(stage) <= 64 or not _STAGE_RE.fullmatch(stage):
                        raise SkillError("Skill stage must be a clean lower-case identifier")
                    original_name = metadata.get("original_name")
                    aliases = (original_name,) if isinstance(original_name, str) and original_name != name else ()
                    spec = SkillSpec(
                        name, description, str(path), hashlib.sha256(raw).hexdigest(),
                        self._names(meta.get("depends_on"), "depends_on"),
                        self._names(meta.get("required_tools"), "required_tools"),
                        preferred, tuple(examples), aliases, stage=stage,
                    )
                    if name in specs:
                        if self.allow_override:
                            fallbacks.setdefault(name, []).append((root, spec))
                            continue
                        raise SkillError("Duplicate skill name across configured roots: " + name)
                    specs[name] = spec
                    spec_roots[name] = root
                except (SkillError, OSError) as exc:
                    if is_override_root:
                        warnings.append({
                            "root": str(root),
                            "path": str(path),
                            "skill": path.parent.name,
                            "error": str(exc),
                        })
                        continue
                    raise

        if isolate_overrides:
            # Isolate broken dependencies/cycles introduced by override roots by
            # reverting to lower-priority fallback or dropping only the broken override.
            while True:
                changed = False
                for name in list(specs):
                    if spec_roots.get(name) == primary_root:
                        continue
                    try:
                        self._resolve(specs, [name])
                    except SkillError as exc:
                        bad_spec = specs[name]
                        warnings.append({
                            "root": str(spec_roots[name]),
                            "path": bad_spec.path,
                            "skill": name,
                            "error": str(exc),
                        })
                        if fallbacks.get(name):
                            next_root, next_spec = fallbacks[name].pop(0)
                            specs[name] = next_spec
                            spec_roots[name] = next_root
                        else:
                            del specs[name]
                            spec_roots.pop(name, None)
                        changed = True
                if not changed:
                    break

        self._resolve(specs, list(specs))
        stamp = self._compute_stamp(self.roots)
        with self._lock:
            if specs != self._specs:
                self.generation += 1
            self._specs = specs
            self.warnings = warnings
            self._snapshot_stamp = stamp
            self._bodies = {key: body for key, body in self._bodies.items()
                            if key[0] in specs and specs[key[0]].fingerprint == key[1]}
            return self.catalog(refresh=False)

    def catalog(self, *, refresh: bool = True):
        if refresh:
            return self.refresh_if_changed()
        with self._lock:
            return {
                "generation": self.generation,
                "skills": [self._specs[name].public() for name in sorted(self._specs)],
                "warnings": list(self.warnings),
            }

    def get(self, name: str, *, refresh: bool = True) -> SkillSpec | None:
        if refresh:
            self.refresh_if_changed()
        with self._lock:
            return self._specs.get(name)

    def list_resources(self, name: str) -> list[str]:
        """List safe relative non-SKILL.md resource files bundled under a skill directory."""
        with self._lock:
            spec = self._specs.get(name)
        if spec is None:
            return []
        base = Path(spec.path).parent.resolve()
        if not base.is_dir() or base.is_symlink():
            return []
        found: list[str] = []
        for directory, folders, filenames in os.walk(base, followlinks=False):
            folders[:] = sorted(
                folder for folder in folders
                if not folder.startswith(".")
                and folder not in ("node_modules", "__pycache__")
                and not (Path(directory) / folder).is_symlink()
            )
            for filename in sorted(filenames):
                if filename.startswith("."):
                    continue
                candidate = Path(directory) / filename
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                if candidate.resolve() == Path(spec.path).resolve():
                    continue
                try:
                    rel = candidate.resolve().relative_to(base).as_posix()
                except ValueError:
                    continue
                found.append(rel)
        return sorted(found)

    def load(self, names, *, allowed_tools=None, refresh=True):
        """Load dependency-first bodies; edits with unchanged mtime still invalidate."""
        if isinstance(names, str):
            names = [names]
        if not names:
            return []
        if refresh:
            self.refresh()
        with self._lock:
            ordered = self._resolve(self._specs, names)
            result = []
            for name in ordered:
                spec = self._specs[name]
                if allowed_tools is not None and not set(spec.required_tools).issubset(allowed_tools):
                    raise SkillError("Skill requires tools not granted to this session: " + name)
                key = (name, spec.fingerprint)
                if key not in self._bodies:
                    raw, text = self._read(Path(spec.path))
                    if hashlib.sha256(raw).hexdigest() != spec.fingerprint:
                        raise SkillError("Skill changed during loading; refresh and retry")
                    self._bodies[key] = self._frontmatter(text)[1]
                result.append({**spec.public(), "body": self._bodies[key]})
            return result
