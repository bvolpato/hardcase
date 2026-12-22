"""Small, atomic file store for cases and real run evidence."""

from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlparse

import yaml

from .harnesses import network_domains
from .schema import valid_id, valid_timeout

MAX_CASE_BYTES = 256 * 1024
MAX_EVENTS_BYTES = 64 * 1024 * 1024
MAX_EVENT_RECORD_BYTES = 64 * 1024 * 1024
EVENT_STREAM_GAP = "hardcase.event_stream_gap"


def default_data_dir() -> Path:
    """Default local state directory (~/.hardcase), overridable via HARDCASE_DATA_DIR."""
    configured = os.environ.get("HARDCASE_DATA_DIR", "").strip()
    return (
        Path(configured).expanduser().resolve()
        if configured
        else (Path.home() / ".hardcase").resolve()
    )


def default_cases_dirs() -> list[Path]:
    """Optional extra drop-in prompt folders from HARDCASE_CASES_DIR."""
    raw = os.environ.get("HARDCASE_CASES_DIR", "").strip()
    if not raw:
        return []
    return [Path(part).expanduser().resolve() for part in raw.split(os.pathsep) if part.strip()]


def iter_jsonl_records(
    handle: BinaryIO, *, source: str, byte_limit: int | None = None, strict: bool = False
) -> Iterator[dict]:
    """Scan every record in a file snapshot, bounding each allocation, not the log.

    Oversized or malformed JSON objects produce explicit internal diagnostics.
    Plain CLI progress lines remain tolerated. A huge record is drained in
    bounded chunks so valid terminal/accounting records after it are still read.
    """
    remaining = byte_limit
    while remaining is None or remaining > 0:
        budget = MAX_EVENT_RECORD_BYTES + 1
        if remaining is not None:
            budget = min(budget, remaining)
        line = handle.readline(budget)
        if not line:
            if remaining:
                yield {
                    "type": EVENT_STREAM_GAP,
                    "source": source,
                    "reason": "file_changed_during_read",
                    "bytes_skipped": remaining,
                }
            break
        if remaining is not None:
            remaining -= len(line)
        if len(line) > MAX_EVENT_RECORD_BYTES:
            skipped = len(line)
            while not line.endswith(b"\n") and (remaining is None or remaining > 0):
                budget = MAX_EVENT_RECORD_BYTES + 1
                if remaining is not None:
                    budget = min(budget, remaining)
                line = handle.readline(budget)
                if not line:
                    break
                skipped += len(line)
                if remaining is not None:
                    remaining -= len(line)
            yield {
                "type": EVENT_STREAM_GAP,
                "source": source,
                "reason": "record_too_large",
                "bytes_skipped": skipped,
            }
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            if strict or line.lstrip().startswith(b"{"):
                yield {
                    "type": EVENT_STREAM_GAP,
                    "source": source,
                    "reason": "invalid_json_record",
                    "bytes_skipped": len(line),
                }
            continue
        if isinstance(event, dict):
            yield event


def _confined(base: Path, path: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(base.resolve()):
        raise ValueError("Path escapes the store")
    return resolved


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _yaml(text: str, label: str) -> Any:
    try:
        return yaml.load(text, Loader=_YAML_LOADER)
    except (yaml.YAMLError, RecursionError) as error:
        raise ValueError(f"Invalid YAML in {label}: {error}") from error


def _stat_version(path: Path) -> tuple | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _lstat_version(path: Path) -> tuple | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _json_compatible(value: Any, label: str) -> None:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError(f"{label} must contain JSON-compatible values") from error


def _string_list(metadata: dict, key: str) -> list[str]:
    value = metadata.get(key, [])
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{key} must be a list of strings")
    return value


def _plain_case_markdown(case_id: str, body: str) -> str:
    """Wrap a plain drop-in prompt file in valid Hardcase YAML frontmatter."""
    cleaned = body.strip()
    title = " ".join(part.capitalize() for part in re.split(r"[-_.]+", case_id) if part) or case_id
    first_line = next(
        (line.strip().lstrip("#").strip() for line in cleaned.splitlines() if line.strip()),
        "",
    )
    metadata = {
        "id": case_id,
        "title": title,
        "summary": first_line[:140],
        "suite": "custom",
        "tags": ["custom", "no-internal-data"],
        "data_scope": "none",
        "concurrency": "parallel",
        "timeout_seconds": 3600,
        "artifact_patterns": ["**/*"],
        "external_artifacts": [],
        "hero_images": ["screenshot:*"],
    }
    frontmatter = yaml.safe_dump(metadata, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{frontmatter}\n---\n\n{cleaned}\n"


def parse_case(case_id: str, markdown: str, *, allow_plain: bool = False) -> dict:
    valid_id(case_id)
    if not isinstance(markdown, str):
        raise ValueError("Case markdown must be text")
    if len(markdown.encode("utf-8")) > MAX_CASE_BYTES:
        raise ValueError(f"Case exceeds {MAX_CASE_BYTES} bytes")
    lines = markdown.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        if allow_plain:
            markdown = _plain_case_markdown(case_id, markdown)
            lines = markdown.splitlines(keepends=True)
        else:
            raise ValueError("Case must start with YAML frontmatter (---)")
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
    if end is None:
        raise ValueError("Case YAML frontmatter has no closing ---")
    metadata = _yaml("".join(lines[1:end]), case_id)
    if not isinstance(metadata, dict):
        raise ValueError("Case frontmatter must be a mapping")
    if any(not isinstance(key, str) for key in metadata):
        raise ValueError("Case frontmatter keys must be strings")
    if metadata.get("id", case_id) != case_id:
        raise ValueError(f"Case ID cannot change: expected {case_id}")
    timeout = valid_timeout(metadata.get("timeout_seconds", 3600))
    for key, default in (("title", case_id), ("summary", ""), ("suite", "custom")):
        if not isinstance(metadata.get(key, default), str):
            raise ValueError(f"{key} must be text")
    concurrency = metadata.get("concurrency", "serial")
    if concurrency not in ("serial", "parallel"):
        raise ValueError("concurrency must be serial or parallel")
    if concurrency == "parallel" and (
        metadata.get("data_scope") == "internal"
        or "internal-data" in _string_list(metadata, "tags")
        or metadata.get("external_artifacts")
    ):
        raise ValueError("Parallel cases must not use internal data or external artifacts")
    repository = metadata.get("repository")
    if repository is not None:
        if not isinstance(repository, dict) or not isinstance(repository.get("url"), str):
            raise ValueError("repository must be a mapping with a URL")
        url = urlparse(repository["url"])
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("repository.url must be an HTTPS URL without credentials")
    launch = metadata.get("launch")
    if launch is not None:
        if not isinstance(launch, dict):
            raise ValueError("launch must be a mapping")
        command = launch.get("command")
        if (
            not isinstance(command, list)
            or not command
            or any(not isinstance(arg, str) or not arg for arg in command)
        ):
            raise ValueError("launch.command must be a nonempty list of arguments")
        if "cwd" in launch and not isinstance(launch["cwd"], str):
            raise ValueError("launch.cwd must be text")
    if metadata.get("dependency_script") is not None:
        from .dependencies import validate_reference, validate_timeout

        validate_reference(metadata["dependency_script"])
        if "dependency_timeout_seconds" in metadata:
            validate_timeout(metadata["dependency_timeout_seconds"])
    if metadata.get("host_tools") is not None:
        from .host_tools import validate_tools

        validate_tools(metadata["host_tools"])
    if "network_domains" in metadata:
        network_domains({"network_domains": metadata["network_domains"]})
    case = dict(metadata)
    case.update(
        id=case_id,
        title=metadata.get("title", case_id),
        summary=metadata.get("summary", ""),
        suite=metadata.get("suite", "custom"),
        tags=_string_list(metadata, "tags"),
        timeout_seconds=timeout,
        concurrency=concurrency,
        artifact_patterns=_string_list(metadata, "artifact_patterns"),
        external_artifacts=_string_list(metadata, "external_artifacts"),
        repository=repository,
        launch=launch,
        markdown=markdown,
        prompt="".join(lines[end + 1 :]).strip(),
        revision=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
    )
    _json_compatible(case, "Case metadata")
    return case


class Store:
    def __init__(
        self,
        root: Path,
        data_dir: Path | None = None,
        cases_dirs: list[Path] | None = None,
    ):
        self.root = Path(root).resolve()
        # An explicit state directory is an operator-selected base, not a path
        # supplied by a generated run. Catalog/configuration stay under root,
        # and user drop-in cases/profiles under data_dir extend or override them.
        self.data = (
            Path(data_dir).expanduser().resolve()
            if data_dir is not None
            else _confined(self.root, self.root / ".hardcase")
        )
        self.runs_dir = _confined(self.data, self.data / "runs")
        self.user_cases_dir = _confined(self.data, self.data / "cases")
        self.extra_cases_dirs = [Path(path).expanduser().resolve() for path in (cases_dirs or [])]
        self.lock = threading.RLock()
        self._case_cache: dict[str, tuple[Path, tuple, str]] = {}
        self._profiles_cache: tuple[tuple[tuple | None, tuple | None], str] | None = None
        self._suites_cache: (
            tuple[tuple[tuple | None, tuple | None], tuple[str, ...], str] | None
        ) = None
        self._run_cache: dict[str, tuple[tuple, bytes]] = {}
        # Imported here because the results bundle code imports this module.
        from .published import PublishedRuns

        self.published = PublishedRuns(self.root / "results")

    def cases_dirs(self) -> list[Path]:
        """Ordered case directories; later directories override earlier ones by case ID."""
        directories: list[Path] = []
        for candidate in (self.root / "cases", self.user_cases_dir, *self.extra_cases_dirs):
            resolved = candidate.resolve()
            if resolved not in directories:
                directories.append(resolved)
        return directories

    def _is_dropin_dir(self, directory: Path) -> bool:
        return directory.resolve() != (self.root / "cases").resolve()

    def _discover_case_files(self) -> dict[str, tuple[Path, bool]]:
        found: dict[str, tuple[Path, bool]] = {}
        for directory in self.cases_dirs():
            if not directory.is_dir():
                continue
            dropin = self._is_dropin_dir(directory)
            # In drop-in folders, .md wins over .txt if both exist for the same stem.
            patterns = ("*.txt", "*.md") if dropin else ("*.md",)
            for pattern in patterns:
                for path in sorted(directory.glob(pattern)):
                    if not path.is_file():
                        continue
                    try:
                        case_id = valid_id(path.stem)
                    except ValueError:
                        continue
                    found[case_id] = (_confined(directory, path), dropin)
        return found

    def _case_path(self, case_id: str) -> Path:
        valid_id(case_id)
        discovered = self._discover_case_files()
        if case_id in discovered:
            return discovered[case_id][0]
        directory = _confined(self.root, self.root / "cases")
        return _confined(directory, directory / f"{case_id}.md")

    def cases(self) -> list[dict]:
        with self.lock:
            return [self.case(case_id) for case_id in sorted(self._discover_case_files())]

    def case(self, case_id: str) -> dict:
        with self.lock:
            valid_id(case_id)
            discovered = self._discover_case_files()
            if case_id in discovered:
                path, allow_plain = discovered[case_id]
            else:
                path, allow_plain = self._case_path(case_id), False
            version = _stat_version(path)
            if version is not None:
                cached = self._case_cache.get(case_id)
                if cached is not None and cached[0] == path and cached[1] == version:
                    return json.loads(cached[2])
            with path.open("rb") as handle:
                content = handle.read(MAX_CASE_BYTES + 1)
                info = os.fstat(handle.fileno())
            if len(content) > MAX_CASE_BYTES:
                raise ValueError(f"Case exceeds {MAX_CASE_BYTES} bytes")
            try:
                markdown = content.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError("Case markdown must be UTF-8") from error
            case = parse_case(case_id, markdown, allow_plain=allow_plain)
            fver = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            self._case_cache[case_id] = (path, fver, json.dumps(case, ensure_ascii=False))
            return case

    def save_case(self, case_id: str, markdown: str) -> dict:
        with self.lock:
            case = parse_case(case_id, markdown)
            discovered = self._discover_case_files()
            if case_id in discovered:
                path = discovered[case_id][0]
            else:
                directory = _confined(self.root, self.root / "cases")
                path = _confined(directory, directory / f"{case_id}.md")
            atomic_write(path, markdown)
            self._case_cache.pop(case_id, None)
            self._suites_cache = None
            return case

    def _read_profiles_file(self, path: Path) -> dict:
        with path.open("rb") as handle:
            raw = handle.read()
        config = _yaml(raw.decode("utf-8"), path.name)
        if not isinstance(config, dict) or not isinstance(config.get("profiles", []), list):
            raise ValueError(f"{path.name} must contain a profiles list")
        if not isinstance(config.get("pricing", {}), dict):
            raise ValueError(f"{path.name} pricing must be a mapping")
        renames = config.get("model_renames", {})
        if not isinstance(renames, dict) or not all(
            isinstance(name, str) and name for pair in renames.items() for name in pair
        ):
            raise ValueError(f"{path.name} model_renames must map model names to model names")
        return config

    def _profiles_config(self) -> dict:
        base_path = _confined(self.root, self.root / "profiles.yaml")
        user_path = _confined(self.data, self.data / "profiles.yaml")
        versions = (_stat_version(base_path), _stat_version(user_path))
        if self._profiles_cache is not None and self._profiles_cache[0] == versions:
            return json.loads(self._profiles_cache[1])
        if versions == (None, None):
            default = {"profiles": [], "pricing": {}, "model_renames": {}}
            self._profiles_cache = (versions, json.dumps(default))
            return default
        base = (
            self._read_profiles_file(base_path)
            if versions[0] is not None
            else {"profiles": [], "pricing": {}, "model_renames": {}}
        )
        merged_profiles = list(base.get("profiles", []))
        merged_pricing = dict(base.get("pricing", {}))
        merged_renames = dict(base.get("model_renames", {}))
        if versions[1] is not None and user_path != base_path:
            overlay = self._read_profiles_file(user_path)
            index_by_id = {
                profile["id"]: idx
                for idx, profile in enumerate(merged_profiles)
                if isinstance(profile, dict) and isinstance(profile.get("id"), str)
            }
            for profile in overlay.get("profiles", []):
                if isinstance(profile, dict) and profile.get("id") in index_by_id:
                    merged_profiles[index_by_id[profile["id"]]] = profile
                else:
                    merged_profiles.append(profile)
            merged_pricing.update(overlay.get("pricing", {}))
            merged_renames.update(overlay.get("model_renames", {}))
        config = {
            "profiles": merged_profiles,
            "pricing": merged_pricing,
            "model_renames": merged_renames,
        }
        try:
            serialized = json.dumps(config, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError) as error:
            raise ValueError("Profile configuration must contain JSON-compatible values") from error
        self._profiles_cache = (versions, serialized)
        return config

    def profiles(self) -> list[dict]:
        with self.lock:
            profiles = self._profiles_config().get("profiles", [])
            seen = set()
            for profile in profiles:
                if not isinstance(profile, dict):
                    raise ValueError("Each profile must be a mapping")
                profile_id = valid_id(profile.get("id"))
                if profile_id in seen:
                    raise ValueError(f"Duplicate profile ID: {profile_id}")
                seen.add(profile_id)
                for field in ("harness", "model"):
                    if not isinstance(profile.get(field), str) or not profile[field]:
                        raise ValueError(f"Profile {profile_id} requires {field}")
                if not isinstance(profile.get("options", {}), dict):
                    raise ValueError(f"Profile {profile_id} options must be a mapping")
            return profiles

    def profile(self, profile_id: str) -> dict:
        valid_id(profile_id)
        for profile in self.profiles():
            if profile["id"] == profile_id:
                return profile
        raise KeyError(f"Unknown profile: {profile_id}")

    def pricing(self) -> dict:
        with self.lock:
            return self._profiles_config().get("pricing", {})

    def model_renames(self) -> dict[str, str]:
        with self.lock:
            return self._profiles_config().get("model_renames", {})

    def suites(self) -> dict:
        with self.lock:
            base_path = _confined(self.root, self.root / "suites.yaml")
            user_path = _confined(self.data, self.data / "suites.yaml")
            versions = (_stat_version(base_path), _stat_version(user_path))
            case_ids = tuple(sorted(self._discover_case_files()))
            if (
                self._suites_cache is not None
                and self._suites_cache[0] == versions
                and self._suites_cache[1] == case_ids
            ):
                return json.loads(self._suites_cache[2])
            if versions == (None, None):
                default = {"all": list(case_ids)} if case_ids else {}
                self._suites_cache = (versions, case_ids, json.dumps(default, ensure_ascii=False))
                return default
            suites: dict = {}
            for path, version in ((base_path, versions[0]), (user_path, versions[1])):
                if version is None:
                    continue
                with path.open("rb") as handle:
                    raw = handle.read()
                parsed = _yaml(raw.decode("utf-8"), path.name)
                if not isinstance(parsed, dict):
                    raise ValueError(f"{path.name} must contain a mapping")
                suites.update(parsed)
            for suite, members in suites.items():
                if suite == "all" and members == "*":
                    suites[suite] = [case["id"] for case in self.cases()]
                    continue
                if not isinstance(suite, str) or not isinstance(members, list):
                    raise ValueError("Each suite must map a name to a list of case IDs")
                for member in members:
                    valid_id(member)
            self._suites_cache = (versions, case_ids, json.dumps(suites, ensure_ascii=False))
            return suites

    def _runs_directory(self) -> Path:
        directory = self.runs_dir.resolve()
        # self.data was canonicalized when selected. Do not follow a later
        # replacement of that base (or runs/) into a different state directory.
        if not directory.is_relative_to(self.data):
            raise ValueError("Path escapes the store")
        return directory

    def _local_run_dir(self, run_id: str) -> Path:
        directory = self._runs_directory()
        return _confined(directory, directory / valid_id(run_id))

    def is_published_only(self, run_id: str) -> bool:
        """True for a run that exists only as a results/ zip, not in the local archive."""
        return not self._local_run_dir(run_id).exists() and self.published.has(run_id)

    def run_dir(self, run_id: str) -> Path:
        if self.is_published_only(run_id):
            # Unpacked into a temporary cache on first use; the local archive always wins.
            return self.published.unpack(run_id)
        return self._local_run_dir(run_id)

    def _read_local_run(self, run_id: str, run_path: Path) -> dict:
        json_path = run_path / "run.json"
        if run_path.is_symlink() or json_path.is_symlink():
            json_path = _confined(run_path, json_path)
        version = _lstat_version(json_path)
        cached = self._run_cache.get(run_id) if version is not None else None
        if cached is not None and cached[0] == version:
            raw = cached[1]
        else:
            with json_path.open("rb") as handle:
                raw = handle.read()
                info = os.fstat(handle.fileno())
            fver = (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
            self._run_cache[run_id] = (fver, raw)
        try:
            run = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid run record for {run_id}: {error}") from error
        if not isinstance(run, dict) or run.get("id") != run_id:
            raise ValueError(f"Invalid run record for {run_id}")
        return run

    def local_run_dirs(
        self,
    ) -> tuple[Path, dict[str, tuple[Path, tuple | None, tuple | None, tuple | None]]]:
        """Fast stat snapshot of local runs without parsing JSON."""
        directory = self._runs_directory()
        entries: dict[str, tuple[Path, tuple | None, tuple | None, tuple | None]] = {}
        if not directory.exists():
            return directory, entries
        with os.scandir(directory) as scanner:
            for entry in scanner:
                if not entry.is_dir():
                    continue
                run_path = Path(entry.path)
                run_json_ver = _lstat_version(run_path / "run.json")
                if run_json_ver is None:
                    continue
                entries[entry.name] = (
                    run_path,
                    run_json_ver,
                    _lstat_version(run_path / "gateway-usage.jsonl"),
                    _lstat_version(run_path / "workspace" / "hardcase-app.json"),
                )
        return directory, entries

    def runs(self, *, published: bool = False) -> list[dict]:
        """Local runs. `published=True` also lists runs that exist only as results/ zips."""
        with self.lock:
            directory = self._runs_directory()
            runs = []
            local_dirs: set[str] = set()
            if directory.exists():
                with os.scandir(directory) as scanner:
                    for entry in scanner:
                        if not entry.is_dir():
                            continue
                        local_dirs.add(entry.name)
                        run_path = Path(entry.path)
                        if (run_path / "run.json").is_file():
                            valid_id(entry.name)
                            runs.append(self._read_local_run(entry.name, run_path))
            if published:
                missing_ids = [
                    run_id for run_id in self.published.ids() if run_id not in local_dirs
                ]
                if missing_ids:
                    runs.extend(self.published.records(missing_ids))
            return sorted(
                runs, key=lambda run: (run.get("created_at", ""), run["id"]), reverse=True
            )

    def run(self, run_id: str) -> dict:
        with self.lock:
            if self.is_published_only(run_id):
                return self.published.record(run_id)
            run_path = self.run_dir(run_id)
            return self._read_local_run(run_id, run_path)

    def save_run(self, run_dict: dict) -> dict:
        with self.lock:
            with self._run_write_lock(run_dict.get("id")):
                return self._persist_run(run_dict)

    @contextmanager
    def _run_write_lock(self, run_id: str):
        directory = self.run_dir(run_id)
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            directory / ".write.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def _persist_run(self, run_dict: dict) -> dict:
        with self.lock:
            run = copy.deepcopy(run_dict)
            directory = self.run_dir(run.get("id"))
            _json_compatible(run, "Run")
            path = _confined(directory, directory / "run.json")
            atomic_write(
                path, json.dumps(run, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
            )
            self._run_cache.pop(run.get("id"), None)
            return run

    def save_pricing(self, model: str, record: dict) -> dict:
        if (
            not isinstance(model, str)
            or not model.strip()
            or len(model) > 200
            or any(ord(char) < 32 for char in model)
        ):
            raise ValueError("Model must be a nonempty identifier of at most 200 characters")
        if not isinstance(record, dict):
            raise ValueError("Pricing must be a mapping")
        _json_compatible(record, "Pricing")
        with self.lock:
            use_user_file = self.data != (self.root / ".hardcase").resolve()
            path = (
                _confined(self.data, self.data / "profiles.yaml")
                if use_user_file
                else _confined(self.root, self.root / "profiles.yaml")
            )
            if path.is_file():
                config = self._read_profiles_file(path)
            else:
                config = {"profiles": [], "pricing": {}}
            config.setdefault("pricing", {})[model] = copy.deepcopy(record)
            atomic_write(path, yaml.safe_dump(config, sort_keys=False, allow_unicode=True))
            self._profiles_cache = None
            return copy.deepcopy(record)

    def update_run(self, run_id: str, **fields: Any) -> dict:
        with self.lock:
            with self._run_write_lock(run_id):
                if "id" in fields and fields["id"] != run_id:
                    raise ValueError("Run ID cannot change")
                run = self.run(run_id)
                run.update(fields)
                return self._persist_run(run)

    def modify_run(self, run_id: str, change: Callable[[dict], None]) -> dict:
        """Read, change, and persist a run under its write lock, so no other writer's fields are lost."""
        with self.lock:
            with self._run_write_lock(run_id):
                run = self.run(run_id)
                change(run)
                if run.get("id") != run_id:
                    raise ValueError("Run ID cannot change")
                return self._persist_run(run)

    def new_run(self, case: dict, profile: dict, *, timeout_seconds: int | None = None) -> dict:
        with self.lock:
            case = copy.deepcopy(case)
            profile = copy.deepcopy(profile)
            budget_override = None
            if timeout_seconds is not None:
                valid_timeout(timeout_seconds)
                budget_override = {
                    "case_timeout_seconds": case["timeout_seconds"],
                    "timeout_seconds": timeout_seconds,
                }
                case["timeout_seconds"] = timeout_seconds
            valid_id(case["id"])
            valid_id(profile["id"])
            now = datetime.now(UTC)
            run_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:12]}"
            directory = self.run_dir(run_id)
            directory.mkdir(parents=True, exist_ok=False)
            for name in ("workspace", "artifacts", "evidence"):
                (directory / name).mkdir()
            atomic_write(directory / "case.md", case["markdown"])
            atomic_write(directory / "prompt.txt", case["prompt"])
            run = {
                "id": run_id,
                "case_id": case["id"],
                "case_title": case.get("title", case["id"]),
                "case_revision": case["revision"],
                "case_snapshot": case,
                "profile_id": profile["id"],
                "profile": profile,
                "pricing_at_start": copy.deepcopy(self.pricing().get(profile["model"])),
                "harness": profile["harness"],
                "model": profile["model"],
                "effort": profile.get("effort"),
                "settings": {
                    "timeout_seconds": case["timeout_seconds"],
                    "options": profile.get("options", {}),
                    **({"budget_override": budget_override} if budget_override else {}),
                },
                "status": "queued",
                "created_at": now.isoformat().replace("+00:00", "Z"),
                "started_at": None,
                "finished_at": None,
                "duration_seconds": None,
                "exit_code": None,
                "error": None,
                "usage": {
                    "input_tokens": None,
                    "output_tokens": None,
                    "cached_input_tokens": None,
                    "total_tokens": None,
                    "reasoning_tokens": None,
                    "cost_usd": None,
                    "cost_source": "unknown",
                    "model_usage": {},
                },
                "validation": {"status": "unverified"},
                "artifacts": [],
                "evidence": [],
                "provenance": {},
                "app": None,
            }
            return self.save_run(run)

    def read_log(self, run_id: str, limit: int = 64000) -> str:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("Log limit must be a nonnegative integer")
        limit = min(limit, MAX_EVENTS_BYTES)
        if limit == 0:
            return ""
        directory = self.run_dir(run_id)
        paths = [directory / "stdout.log", directory / "stderr.log"]
        if not paths[0].exists() and (directory / "events.jsonl").exists():
            paths[0] = directory / "events.jsonl"
        paths = [_confined(directory, path) for path in paths if path.is_file()]
        if not paths:
            return ""
        chunks = []
        budget = max(1, limit // len(paths))
        for path in paths:
            with path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - budget))
                tail = handle.read(budget).decode("utf-8", errors="replace")
            chunks.append(f"[{path.name}]\n{tail}")
        return "\n\n".join(chunks)

    def read_events(self, run_id: str) -> list[dict]:
        """Compatibility list view; accounting callers should use iter_events."""
        return list(self.iter_events(run_id))

    def iter_events(self, run_id: str) -> Iterator[dict]:
        directory = self.run_dir(run_id)
        path = _confined(directory, directory / "events.jsonl")
        if not path.exists():
            return
        with path.open("rb") as handle:
            # Snapshot the length so a prolific live writer cannot keep a
            # refresh scanning forever. The next refresh sees appended bytes.
            yield from iter_jsonl_records(
                handle, source="events.jsonl", byte_limit=os.fstat(handle.fileno()).st_size
            )


def _number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def cost_summary(runs: list[dict], profiles: list[dict] | None = None) -> dict:
    """Sum reported costs only. All supplied states count; unknown is never zero.

    Input tokens already include any cached subset. Pricing and nested model
    usage are deliberately not added to reported run totals a second time.
    """
    profile_map = {profile["id"]: profile for profile in (profiles or [])}
    by_model: dict[tuple, dict] = {}
    by_case: dict[str, dict] = {}

    def blank() -> dict:
        return {
            "known_usd": 0.0,
            "unknown_runs": 0,
            "measured_runs": 0,
            "total_runs": 0,
            "input_tokens": 0,
            "output_tokens": 0,
        }

    totals = blank()
    for run in runs:
        profile = run.get("profile") or profile_map.get(run.get("profile_id"), {})
        model = run.get("model") or profile.get("model") or "unknown"
        harness = run.get("harness") or profile.get("harness") or "unknown"
        effort = run.get("effort") or profile.get("effort") or "default"
        key = (model, harness, effort)
        model_group = by_model.setdefault(
            key, {"model": model, "harness": harness, "effort": effort, **blank()}
        )
        case_id = run.get("case_id") or "unknown"
        case_group = by_case.setdefault(
            case_id, {"case_id": case_id, "case_title": run.get("case_title") or case_id, **blank()}
        )
        usage = run.get("usage") or {}
        cost = usage.get("cost_usd")
        for group in (totals, model_group, case_group):
            group["total_runs"] += 1
            if _number(cost):
                group["known_usd"] += cost
                group["measured_runs"] += 1
            else:
                group["unknown_runs"] += 1
            for token_field in ("input_tokens", "output_tokens"):
                tokens = usage.get(token_field)
                if _number(tokens):
                    group[token_field] += tokens
    return {
        **totals,
        "by_model": sorted(
            by_model.values(),
            key=lambda row: (-row["known_usd"], row["model"], row["harness"], row["effort"]),
        ),
        "by_case": sorted(by_case.values(), key=lambda row: (-row["known_usd"], row["case_id"])),
    }
