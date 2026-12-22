"""Fail-closed sanitation of an *export copy*, never a live run directory.

``clean`` means the configured Gitleaks and structural checks completed without
findings, not that arbitrary encrypted data has been classified. Scanner output
and extracted secret values are private implementation details. No generated
program is executed. Callers must refuse publication unless ``clean is True``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

MASK = "[REDACTED]"
VERSION = "8.30.1"
MAX_PASSES = 4
SCANNER_SECONDS = 300
PROCESS_SECONDS = 330
_CONFIG = "title = 'Hardcase controlled export scan'\n[extend]\nuseDefault = true\n"
_SECRET_KEYS = {
    "ownertoken",
    "auth",
    "authorization",
    "authentication",
    "apikey",
    "ddappkey",
    "password",
    "passwd",
    "pwd",
    "secret",
    "clientsecret",
    "privatekey",
    "secretkey",
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "sessiontoken",
    "bearertoken",
    "authtoken",
    "token",
    "cookie",
    "setcookie",
    "awsaccesskeyid",
    "awssecretaccesskey",
    "awssessiontoken",
    "accesskeyid",
    "credentials",
    "claudecodeclientdataurl",
    "cloudsdkproxyusername",
    "cloudsdkproxypassword",
    "oauth",
    "oauthtoken",
}
_KEY_SUFFIXES = (
    "apikey",
    "password",
    "passwd",
    "clientsecret",
    "privatekey",
    "secretkey",
)
_STRUCTURED_SUFFIXES = {".json", ".jsonl", ".ndjson"}
_PACE_SHA256 = "32de74f64733336fe6ba93681af7ceaaca75e9910055d91ffd244fa7af1b7b52"
_API_RS_FIXTURE_SHA256 = "437f2bf0b95975f714a7d86f5d8058f0b290496374428d2694b69037c0a30423"
_SCHEMA_SNAPSHOT_NAMES = {
    "agent_schema__agent.json",
    "agent_schema__human.json",
    "help__root___agent.json",
    "cloud_aws_list__agent.json",
    "cloud_aws_list__human.json",
    "logs_--help__agent.json",
    "monitors_--help__agent.json",
    "organizations_list__agent.json",
    "organizations_list__human.json",
}
_USERINFO = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]{1,15}://)([^\s/\"'<>@]+)@")
_SRT = re.compile(r"\bsrt\.[A-Za-z0-9._~+/%=-]{8,}")
_ENV_LINE = re.compile(
    r"(?m)^(?P<lead>[ \t]*(?:export[ \t]+)?)(?P<body>[A-Za-z_][A-Za-z0-9_]*=[^\r\n]*)"
)
_ENV_BINDING = re.compile(
    r"""(?P<prefix>(?P<name>[A-Za-z_][A-Za-z0-9_]*)=)(?P<value>(?P<escaped>\\+["'])(?:(?!(?P=escaped))[^\r\n])*(?P=escaped)|"(?:\\.|[^"\\\r\n])*"|'[^'\r\n]*'|\$\{\{[^\r\n]*?\}\}|[^\s"'\\;]*)"""
)
_AUTH_SCHEMES = {
    "oauth",
    "oauth2",
    "oauth-2",
    "basic",
    "bearer",
    "digest",
    "api-key",
    "api_key",
    "apikey",
    "none",
    "anonymous",
    "disabled",
    "on_install",
}
_AUTH_CONTAINERS = {"auth", "authentication", "authorization", "credentials", "oauth"}
_PLACEHOLDERS = {
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "changeme",
    "change-me",
    "placeholder",
    "example",
    "example-token",
    "dummy",
    "test",
    "testing",
    "not-a-secret",
    "redacted",
    "none",
    "null",
    "undefined",
    "your-api-key",
    "your_api_key",
    "your-token",
    "your_token",
    "synthetic",
}


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _literal_replace(value, secret):
    marker = MASK.encode() if isinstance(value, bytes) else MASK
    segments = value.split(marker)
    count = sum(segment.count(secret) for segment in segments)
    return marker.join(segment.replace(secret, marker) for segment in segments), count


# Environment names that hold credentials. Their values are removed wherever they appear, because a
# transcript can hold a key without the variable name or the shape a scanner rule expects. SESSION
# alone does not count: terminal IDs such as TERM_SESSION_ID are printed often and protect nothing.
_CREDENTIAL_NAME = re.compile(
    r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE", re.IGNORECASE
)


def known_secrets(environment=None) -> set[str]:
    """Credential values from an environment, for exact-copy redaction. Never reported."""
    environment = os.environ if environment is None else environment
    return {
        value
        for name, value in environment.items()
        if _CREDENTIAL_NAME.search(name)
        and len(value) >= 16
        and not re.search(r"\s", value)
        # Socket and config paths match names like SSH_AUTH_SOCK but are not credentials.
        and not value.startswith(("/", "~"))
        and re.search(r"[0-9]", value)
        and re.search(r"[A-Za-z]", value)
    }


def _secret_forms(secret: str) -> set[bytes]:
    forms = {
        secret,
        json.dumps(secret, ensure_ascii=True)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
    }
    forms |= {form.replace("/", "\\/") for form in forms}
    return {form.encode() for form in forms if form and form != MASK}


def _omittable(relative: str) -> bool:
    """A run's unregistered workspace copy can be left out; archived artifacts and evidence cannot."""
    parents = Path(relative).parts[:-1]
    return "workspace" in parents and not {"artifacts", "evidence"} & set(parents)


def _report() -> dict:
    return {
        "clean": False,
        "findings": [],
        "redactions": [],
        "benign_filtered": [],
        "errors": [],
        "files_scanned": 0,
        "passes": 0,
        "scanner": {
            "name": "gitleaks",
            "version": VERSION,
            "max_decode_depth": 5,
            "max_archive_depth": 5,
            "binary_coverage": "additional raw stdin scan",
        },
    }


class SecretScanError(RuntimeError):
    """Operational failure with a JSON-safe report and no scanner diagnostics."""

    def __init__(self, code: str):
        self.report = _report()
        self.report["errors"] = [{"code": code}]
        super().__init__(f"Secret sanitation could not complete ({code}).")


@dataclass(repr=False)
class _Finding:
    path: str
    rule: str
    secret: str
    encoded: bool = False
    binary: bool = False


def _link_target(root: Path, link: Path) -> Path:
    """Resolve relative links without ever traversing outside the export."""

    def resolve(current: Path, parts: tuple[str, ...], active: frozenset[Path]) -> Path:
        for part in parts:
            if not stat.S_ISDIR(current.lstat().st_mode):
                raise SecretScanError("unsafe_symlink_in_export")
            if part == "..":
                if current == root:
                    raise SecretScanError("unsafe_symlink_in_export")
                current = current.parent
                continue
            candidate = current / part
            mode = candidate.lstat().st_mode
            if stat.S_ISLNK(mode):
                if candidate in active or len(active) >= 256:
                    raise SecretScanError("symlink_cycle_in_export")
                raw = os.readlink(candidate)
                target = Path(raw)
                if not raw or target.is_absolute():
                    raise SecretScanError("unsafe_symlink_in_export")
                current = resolve(candidate.parent, target.parts, active | {candidate})
                if raw.endswith("/") and not current.is_dir():
                    raise SecretScanError("unsafe_symlink_in_export")
            elif stat.S_ISREG(mode) or stat.S_ISDIR(mode):
                current = candidate
            else:
                raise SecretScanError("unsafe_symlink_in_export")
        return current

    try:
        target = resolve(root, link.relative_to(root).parts, frozenset())
        if not target.is_relative_to(root):
            raise SecretScanError("unsafe_symlink_in_export")
        return target
    except (OSError, ValueError):
        raise SecretScanError("unsafe_symlink_in_export") from None


def _inventory(root: Path) -> tuple[Path, list[Path]]:
    root = Path(root).absolute()
    try:
        if root.is_symlink() or not root.is_dir() or root.resolve() == Path(root.anchor):
            raise SecretScanError("invalid_export_root")
        root = root.resolve()
        paths = []
        directory_edges: dict[Path, set[Path]] = {root: set()}

        def inventory_error(_):
            raise SecretScanError("export_inventory_failed")

        for directory, dirs, files in os.walk(root, followlinks=False, onerror=inventory_error):
            parent = Path(directory)
            edges = directory_edges.setdefault(parent, set())
            real_dirs = []
            for name in dirs:
                path = parent / name
                if path.is_symlink():
                    target = _link_target(root, path)
                    if target.is_dir():
                        edges.add(target)
                else:
                    edges.add(path)
                    real_dirs.append(name)
            # Never recurse through aliases; their included real targets are
            # reached by the ordinary directory walk and scanned once.
            dirs[:] = real_dirs
            for name in files:
                path = parent / name
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode):
                    target = _link_target(root, path)
                    if target.is_dir():
                        edges.add(target)
                    continue
                if not stat.S_ISREG(mode):
                    raise SecretScanError("nonregular_file_in_export")
                paths.append(path)
        # Directory aliases can make a graph cycle even when resolving any one
        # link terminates (for example a/b->../c and c/d->../a).
        indegree = dict.fromkeys(directory_edges, 0)
        for edges in directory_edges.values():
            for target in edges:
                if target not in indegree:
                    raise SecretScanError("unsafe_symlink_in_export")
                indegree[target] += 1
        ready = [directory for directory, count in indegree.items() if count == 0]
        visited = 0
        while ready:
            directory = ready.pop()
            visited += 1
            for target in directory_edges[directory]:
                indegree[target] -= 1
                if indegree[target] == 0:
                    ready.append(target)
        if visited != len(indegree):
            raise SecretScanError("symlink_cycle_in_export")
        return root, sorted(paths)
    except OSError:
        raise SecretScanError("export_inventory_failed") from None


def _read(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise SecretScanError("nonregular_file_in_export")
            return handle.read()
    except OSError:
        raise SecretScanError("export_read_failed") from None


def _text(data: bytes) -> str | None:
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _sensitive(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return (
        normalized in _SECRET_KEYS
        or normalized.endswith(_KEY_SUFFIXES)
        or bool(
            re.search(r"(?:^|_)(?:access|refresh|session|auth|bearer|api)?_?token$", key.lower())
        )
    )


def _present(value) -> bool:
    return value is not None and value != "" and value != MASK and value != {} and value != []


def _symbolic_reference(value: str) -> bool:
    value = value.strip()
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        value = value[1:-1].strip()
    value = re.sub(r"^(?:Bearer|Basic|Token)\s+", "", value, flags=re.IGNORECASE)
    return bool(
        re.fullmatch(r"\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\}", value)
        or re.fullmatch(
            r"\$\{\{\s*(?:secrets|env|vars|inputs)\.[A-Za-z_][A-Za-z0-9_.-]*\s*\}\}", value
        )
        or re.fullmatch(r"(?:process\.env\.|env:)[A-Za-z_][A-Za-z0-9_]*", value)
        or (
            len(value) <= 80
            and re.fullmatch(r"[A-Z][A-Z0-9_]*_(?:KEY|TOKEN|PASSWORD|SECRET|USERNAME)", value)
        )
    )


def _descriptor(key: str, value) -> bool:
    if not isinstance(value, str):
        return False
    return _symbolic_reference(value) or (
        re.sub(r"[^a-z0-9]", "", key.lower()) in _AUTH_CONTAINERS
        and value.strip().lower() in _AUTH_SCHEMES
    )


def _learnable_structural_value(value: str) -> bool:
    """Do not turn descriptor/reference words into global replacement rules."""
    if len(value) < 8 or value == MASK or _symbolic_reference(value):
        return False
    # Credentials hold no whitespace, as in known_secrets. Commands and descriptions do.
    if re.search(r"\s", value):
        return False
    if value.strip().lower() in _PLACEHOLDERS | _AUTH_SCHEMES:
        return False
    # A literal credential field can still be masked, but public-looking hosts
    # must not become global rules that corrupt source endpoints/provenance.
    if re.fullmatch(
        r"(?:https?://)?(?:[A-Za-z0-9-]+\.)+(?:com|net|org|io|dev|app|cloud|example|test|invalid|local|us|eu)(?::[0-9]+)?(?:/[^\s@]*)?",
        value,
        re.IGNORECASE,
    ):
        return False
    return True


def _public_env_placeholder(name: str, value: str) -> bool:
    return (
        (name.upper() in {"DD_API_KEY", "DD_APP_KEY"} and value == "key")
        or (name.upper() == "DD_APP_KEY" and value == "<key-value-shown-above>")
        or value == "<token>"
        or bool(re.fullmatch(r"your(?:-[a-z0-9]+)*-(?:key|token)", value, re.IGNORECASE))
    )


def _credential_text(
    text: str, *, reviewed_host_fixture: bool = False
) -> tuple[str, list[str], int]:
    values = []

    def assignment(match):
        body, position, output = match["body"], 0, []
        while binding := _ENV_BINDING.match(body, position):
            raw, name = binding["value"], binding["name"]
            quote = binding["escaped"] or (
                raw[0] if len(raw) >= 2 and raw[0] in "\"'" and raw[-1] == raw[0] else ""
            )
            value = raw[len(quote) : -len(quote)] if quote else raw
            if (
                not raw
                and binding.end() < len(body)
                and body[binding.end()] in "\"'\\"
                and _sensitive(name)
            ):
                raise SecretScanError("unparseable_secret_assignment")
            if (
                _sensitive(name)
                and value
                and value != MASK
                and not _descriptor(name, value)
                and not _public_env_placeholder(name, value)
            ):
                values.append(value)
                output.append(binding["prefix"] + quote + MASK + quote)
            else:
                output.append(binding[0])
            position = binding.end()
            spacing = re.match(r"[ \t]+", body[position:])
            if not spacing:
                break
            next_position = position + len(spacing[0])
            if not _ENV_BINDING.match(body, next_position):
                break
            output.append(spacing[0])
            position = next_position
        return match["lead"] + "".join(output) + body[position:]

    def userinfo(match):
        if match[2] in {"redacted", MASK}:
            return match[0]
        # Reviewed GitHub Actions source template, not a resolved credential.
        # Do not generalize to other usernames or mixed/literal passwords.
        if re.fullmatch(r"x-access-token:\$\{[A-Z][A-Z0-9_]*\}", match[2]):
            return match[0]
        # Exact independently reviewed Rust authority-confusion test, bound to
        # its original whole-file hash. This is not a general userinfo allowlist.
        if (
            reviewed_host_fixture
            and match[0] == "https://api.datadoghq.com@"
            and text[match.end() :].startswith("evil.example/api/v2/api_keys")
        ):
            return match[0]
        values.append(match[2])
        return match[1] + "redacted@"

    def identity(match):
        values.append(match[0])
        return MASK

    text = _ENV_LINE.sub(assignment, text)
    text = _USERINFO.sub(userinfo, text)
    text = _SRT.sub(identity, text)
    return text, values, len(values)


def _structured(data: bytes, path: Path) -> tuple[bytes, list[str], int]:
    """Sanitize valid JSON documents/lines; preserve originally invalid text."""
    text = _text(data)
    if text is None:
        return data, [], 0
    reviewed_host_fixture = (
        path.parts[-3:] == ("src", "commands", "api.rs") and _digest(data) == _API_RS_FIXTURE_SHA256
    )
    snapshot_types = (
        path.parent.name == "snapshots"
        and path.parent.parent.name == "tests"
        and path.name in _SCHEMA_SNAPSHOT_NAMES
    )

    def descriptor(key, value):
        return _descriptor(key, value) or (snapshot_types and value == "str")

    if path.suffix.lower() not in _STRUCTURED_SUFFIXES:
        result, values, count = _credential_text(text, reviewed_host_fixture=reviewed_host_fixture)
        return result.encode(), values, count
    secrets: list[str] = []
    count = 0

    def walk(value, depth=0, auth_context=False, credential_key=None):
        nonlocal count
        if depth > 100:
            raise SecretScanError("structured_depth_exceeded")
        if isinstance(value, dict):
            # Also covers header/env records such as {name: API_KEY, value: ...}.
            named = value.get("name", value.get("key"))
            named_secret = isinstance(named, str) and _sensitive(named)
            result = {}
            for key, child in value.items():
                sensitive = _sensitive(key) or (named_secret and key.lower() == "value")
                # A bare numeric token field is commonly telemetry, not a credential.
                metric = isinstance(child, bool) or (
                    (key.lower() == "token" or (named == "token" and key.lower() == "value"))
                    and isinstance(child, (int, float))
                )
                character_token = (
                    not auth_context
                    and key.lower() == "token"
                    and isinstance(child, str)
                    and len(child) == 1
                    and isinstance(value.get("probability"), (int, float))
                    and not isinstance(value.get("probability"), bool)
                    and 0 <= value["probability"] <= 1
                )
                descriptor_key = named if named_secret and key.lower() == "value" else key
                if (
                    sensitive
                    and not metric
                    and not character_token
                    and _present(child)
                    and not isinstance(child, (dict, list))
                    and not descriptor(descriptor_key, child)
                ):
                    if isinstance(child, str):
                        secrets.append(child)
                    result[key] = MASK
                    count += 1
                else:
                    context = (
                        auth_context
                        or (sensitive and isinstance(child, (dict, list)))
                        or re.sub(r"[^a-z0-9]", "", descriptor_key.lower()) in _AUTH_CONTAINERS
                    )
                    # Lists retain their sensitive field/name for primitive
                    # elements. Dictionary elements still inspect their own
                    # keys, so descriptor hosts/schemes are never learned en masse.
                    list_key = descriptor_key if sensitive and isinstance(child, list) else None
                    result[key] = walk(child, depth + 1, context, list_key)
            return result
        if isinstance(value, list):
            return [walk(child, depth + 1, auth_context, credential_key) for child in value]
        list_metric = isinstance(value, bool) or (
            credential_key is not None
            and credential_key.lower() == "token"
            and isinstance(value, (int, float))
        )
        if (
            credential_key is not None
            and not list_metric
            and _present(value)
            and not descriptor(credential_key, value)
        ):
            if isinstance(value, str):
                secrets.append(value)
            count += 1
            return MASK
        if isinstance(value, str):
            # Native logs can contain an entire JSON object as an escaped string.
            if value.lstrip().startswith(("{", "[")):
                try:
                    nested = json.loads(value)
                except (ValueError, RecursionError):
                    pass
                else:
                    before = count
                    changed = walk(nested, depth + 1, auth_context)
                    if count != before:
                        return json.dumps(changed, ensure_ascii=False)
            result, found, changed = _credential_text(value)
            secrets.extend(found)
            count += changed
            return result
        return value

    if path.suffix.lower() == ".json":
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            result, values, count = _credential_text(text)
            return result.encode(), values, count
        result = walk(parsed)
        if count:
            return (
                (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode(),
                secrets,
                count,
            )
        return data, [], 0
    lines = []
    for line in text.splitlines(keepends=True):
        try:
            parsed = json.loads(line)
        except (ValueError, RecursionError):
            result, values, changed = _credential_text(line)
            secrets.extend(values)
            count += changed
            lines.append(result)
            continue
        before = count
        result = walk(parsed)
        ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        lines.append(json.dumps(result, ensure_ascii=False) + ending if count != before else line)
    return "".join(lines).encode(), secrets, count


def _json_literals(data: bytes, path: Path, secrets: set[str]) -> tuple[bytes, int]:
    """JSON parsing covers alternate escapes (including ASCII unicode escapes)."""
    text = _text(data)
    if text is None or path.suffix.lower() not in _STRUCTURED_SUFFIXES:
        return data, 0
    count = 0

    def walk(value):
        nonlocal count
        if isinstance(value, str):
            for secret in sorted(secrets, key=len, reverse=True):
                if secret and secret != MASK:
                    value, occurrences = _literal_replace(value, secret)
                    count += occurrences
            return value
        if isinstance(value, dict):
            return {walk(key): walk(child) for key, child in value.items()}
        if isinstance(value, list):
            return [walk(child) for child in value]
        return value

    if path.suffix.lower() == ".json":
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            return data, 0
        changed = walk(parsed)
        return (
            ((json.dumps(changed, ensure_ascii=False, indent=2) + "\n").encode(), count)
            if count
            else (data, 0)
        )
    lines = []
    for line in text.splitlines(keepends=True):
        try:
            parsed = json.loads(line)
        except (ValueError, RecursionError):
            lines.append(line)
            continue
        before = count
        changed = walk(parsed)
        ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        lines.append(json.dumps(changed, ensure_ascii=False) + ending if count != before else line)
    return "".join(lines).encode(), count


def _formats_preserved(before: bytes, after: bytes, path: Path) -> bool:
    old, new = _text(before), _text(after)
    if old is None or new is None:
        return False
    if path.suffix.lower() == ".json":
        try:
            json.loads(old)
        except (ValueError, RecursionError):
            return True
        try:
            json.loads(new)
            return True
        except (ValueError, RecursionError):
            return False
    if path.suffix.lower() in {".jsonl", ".ndjson"}:
        old_lines, new_lines = old.splitlines(), new.splitlines()
        if len(old_lines) != len(new_lines):
            return False
        for original, changed in zip(old_lines, new_lines, strict=True):
            try:
                json.loads(original)
            except (ValueError, RecursionError):
                continue
            try:
                json.loads(changed)
            except (ValueError, RecursionError):
                return False
    return True


def _replace(path: Path, before: bytes, after: bytes) -> None:
    if before == after:
        return
    if not _formats_preserved(before, after, path):
        raise SecretScanError("redaction_would_break_structured_format")
    temporary = None
    try:
        if _read(path) != before:
            raise SecretScanError("export_changed_during_redaction")
        mode = stat.S_IMODE(path.stat().st_mode)
        fd, temporary = tempfile.mkstemp(prefix=".hardcase-redaction-", dir=path.parent)
        with os.fdopen(fd, "wb") as handle:
            handle.write(after)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except OSError:
        raise SecretScanError("export_rewrite_failed") from None
    finally:
        if temporary is not None:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                raise SecretScanError("temporary_cleanup_failed") from None


class _Scanner:
    def __init__(self, root: Path):
        self.root = root

    def __enter__(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="hardcase-secret-scan-")
        self.directory = Path(self.temporary.name)
        self.directory.chmod(0o700)
        self.config = self.directory / "config.toml"
        self.ignore = self.directory / "empty.ignore"
        self.config.write_text(_CONFIG)
        self.ignore.write_text("")
        self.config.chmod(0o600)
        self.ignore.chmod(0o600)
        self.executable = shutil.which("gitleaks")
        if not self.executable:
            self.temporary.cleanup()
            raise SecretScanError("scanner_missing")
        if Path(self.executable).resolve().is_relative_to(self.root):
            self.temporary.cleanup()
            raise SecretScanError("scanner_inside_export")
        self.environment = {
            key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ
        }
        self.environment.update(LANG="C", LC_ALL="C")
        try:
            result = self._call([self.executable, "version"], timeout=10)
            if result.returncode != 0 or result.stdout.strip() != VERSION.encode():
                raise SecretScanError("unsupported_scanner_version")
        except BaseException:
            self.temporary.cleanup()
            raise
        return self

    def __exit__(self, *_):
        self.temporary.cleanup()

    def _call(self, args, *, input_file=None, timeout=PROCESS_SECONDS):
        try:
            return subprocess.run(
                args,
                stdin=input_file or subprocess.DEVNULL,
                capture_output=True,
                cwd=self.directory,
                env=self.environment,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise SecretScanError("scanner_timeout") from None
        except OSError:
            raise SecretScanError("scanner_execution_failed") from None

    def scan(self, root: Path, *, binary: Path | None = None) -> list[_Finding]:
        args = [self.executable, "stdin"] if binary else [self.executable, "dir", str(root)]
        args += [
            "--config",
            str(self.config),
            "--gitleaks-ignore-path",
            str(self.ignore),
            "--ignore-gitleaks-allow",
            "--max-decode-depth",
            "5",
            "--max-archive-depth",
            "5",
            "--max-target-megabytes",
            "0",
            "--timeout",
            str(SCANNER_SECONDS),
            "--report-format",
            "json",
            "--report-path",
            "-",
            "--exit-code",
            "17",
            "--no-banner",
            "--no-color",
            "--log-level",
            "error",
        ]
        if binary:
            try:
                with binary.open("rb") as handle:
                    result = self._call(args, input_file=handle)
            except OSError:
                raise SecretScanError("binary_read_failed") from None
        else:
            result = self._call(args)
        if result.returncode not in {0, 17}:
            raise SecretScanError("scanner_failed")
        if result.stderr.strip():
            raise SecretScanError("scanner_reported_error")
        try:
            rows = json.loads(result.stdout)
        except (ValueError, UnicodeDecodeError):
            raise SecretScanError("scanner_invalid_report") from None
        if rows is None and result.returncode == 0:
            rows = []
        if not isinstance(rows, list) or bool(rows) != (result.returncode == 17):
            raise SecretScanError("scanner_inconsistent_report")
        findings = []
        for row in rows:
            if not isinstance(row, dict):
                raise SecretScanError("scanner_invalid_finding")
            secret, rule, filename = row.get("Secret"), row.get("RuleID"), row.get("File")
            if not isinstance(secret, str) or not secret or not isinstance(rule, str):
                raise SecretScanError("scanner_invalid_finding")
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", rule):
                raise SecretScanError("scanner_invalid_rule")
            if binary:
                relative = binary.relative_to(root).as_posix()
            else:
                if not isinstance(filename, str) or not filename:
                    raise SecretScanError("scanner_invalid_path")
                path = Path(filename)
                if not path.is_absolute():
                    path = root / path
                try:
                    relative = path.resolve().relative_to(root).as_posix()
                except ValueError:
                    raise SecretScanError("scanner_path_outside_export") from None
            tags = row.get("Tags") or []
            encoded = any(isinstance(tag, str) and tag.startswith("decoded:") for tag in tags)
            findings.append(_Finding(relative, rule, secret, encoded, binary is not None))
        return findings


def _safe_path(path: str, secrets: set[str]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        if len(secret) >= 4:
            path, _ = _literal_replace(path, secret)
    return path


def _summary(findings: list[_Finding], secrets: set[str]) -> list[dict]:
    counts = Counter((_safe_path(item.path, secrets), item.rule) for item in findings)
    return [
        {"path": path, "rule": rule, "count": count}
        for (path, rule), count in sorted(counts.items())
    ]


def _benign_reason(root: Path, finding: _Finding) -> str | None:
    """Narrow, independently reviewed semantic false positives; never global IDs."""
    if finding.encoded or finding.binary:
        return None
    path = root / finding.path
    if not path.is_file():
        return None
    data = _read(path)
    secret = finding.secret
    if finding.rule == "generic-api-key" and finding.path.endswith("workspace/assets/pace.js"):
        if _digest(data) != _PACE_SHA256:
            return None
        text = data.decode("utf-8")
        declaration = re.search(r"\bconst\s+STORAGE_KEY\s*=\s*(['\"])([^'\"\r\n]+)\1", text)
        if (
            declaration
            and declaration[2] == secret
            and all(
                re.search(r"localStorage\." + method + r"\(\s*STORAGE_KEY\b", text)
                for method in ("getItem", "setItem")
            )
        ):
            return "verified_local_storage_namespace"
        return None
    hex40 = finding.rule == "sourcegraph-access-token" and bool(
        re.fullmatch(r"[0-9a-f]{40}", secret)
    )
    hex64 = finding.rule == "generic-api-key" and bool(re.fullmatch(r"[0-9a-f]{64}", secret))
    if not (hex40 or hex64 or finding.rule == "generic-api-key"):
        return None
    if path.suffix.lower() not in _STRUCTURED_SUFFIXES:
        return None
    try:
        if path.suffix.lower() == ".json":
            documents = [json.loads(data)]
        else:
            documents = [json.loads(line) for line in data.decode().splitlines() if secret in line]
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None

    def leaves(value, trail=()):
        if isinstance(value, str) and secret in value:
            yield trail, value
        elif isinstance(value, dict):
            for key, child in value.items():
                if secret in key:
                    yield (*trail, "<key>"), key
                yield from leaves(child, (*trail, key))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                yield from leaves(child, (*trail, index))

    run_dir = next(
        (
            parent
            for parent in path.parents
            if parent.is_relative_to(root) and (parent / "run.json").is_file()
        ),
        None,
    )
    run = {}
    if run_dir:
        try:
            run = json.loads(_read(run_dir / "run.json"))
        except (ValueError, RecursionError):
            return None

    controls = {
        "keys",
        "wasd",
        "arrow",
        "arrows",
        "space",
        "shift",
        "escape",
        "esc",
        "enter",
        "tab",
        "up",
        "down",
        "left",
        "right",
        "mouse",
        "click",
        "move",
        "movement",
        "attack",
        "interact",
        "cast",
        "spell",
        "spells",
        "potion",
        "potions",
        "inventory",
        "equipment",
        "backpack",
        "map",
        "minimap",
        "chat",
        "use",
        "toggle",
        "walk",
        "run",
        "sprint",
        "jump",
        "restart",
        "retry",
        "or",
        "and",
    }
    words = re.findall(r"[A-Za-z0-9]+", secret.lower())
    keyboard = (
        finding.rule == "generic-api-key"
        and len(words) >= 2
        and all(
            word in controls or re.fullmatch(r"[a-z0-9]|f(?:[1-9]|1[0-2])", word) for word in words
        )
    )
    synthetic_texts = set()
    if keyboard and run_dir and (run_dir / "events.jsonl").is_file():
        for line in _read(run_dir / "events.jsonl").decode("utf-8").splitlines():
            if secret not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "user" and event.get("isSynthetic") is True:
                for content in event.get("message", {}).get("content", []):
                    if isinstance(content, dict) and content.get("type") == "text":
                        text = content.get("text", "")
                        key_lines = re.findall(r"(?im)^\s*(?:[-*]\s*)?Keys:\s*[^\n]*", text)
                        if any(secret in line for line in key_lines):
                            synthetic_texts.add(text)

    verified_pin = False
    if hex40 and run_dir and run.get("case_id") == "05-pup":
        manifest, lock = run_dir / "workspace/Cargo.toml", run_dir / "workspace/Cargo.lock"
        if manifest.is_file() and lock.is_file():
            first, second = _read(manifest).decode("utf-8"), _read(lock).decode("utf-8")
            repository = "github.com/DataDog/datadog-api-client-rust"
            verified_pin = (
                repository in first
                and repository in second
                and bool(re.search(r"\brev\s*=\s*['\"]" + secret + r"['\"]", first))
                and ("#" + secret in second or "rev=" + secret in second)
            )
    reasons = []
    for document in documents:
        for trail, value in leaves(document):
            if (
                hex40
                and path.name == "events.jsonl"
                and trail == ("part", "snapshot")
                and value == secret
                and document.get("type") in {"step_start", "step_finish"}
                and document.get("part", {}).get("type") == document["type"].replace("_", "-")
            ):
                reasons.append("native_opencode_git_snapshot")
            elif (
                hex40
                and path.name == "run.json"
                and trail == ("provenance", "repository", "revision")
                and value == secret
            ):
                reasons.append("repository_git_revision")
            elif (
                keyboard
                and value in synthetic_texts
                and (
                    (
                        path.name == "events.jsonl"
                        and document.get("isSynthetic") is True
                        and document.get("type") == "user"
                    )
                    or (
                        path.name == "run.json"
                        and len(trail) == 3
                        and trail[0] == "messages"
                        and trail[2] == "text"
                    )
                )
            ):
                reasons.append("native_synthetic_keyboard_controls")
            elif (
                hex64
                and path.name == "report.json"
                and "/evidence/independent-qa/" in "/" + finding.path
                and len(trail) == 2
                and trail[0] in {"source_hashes_before", "source_hashes_after"}
                and value == secret
                and any(
                    item.get("path") == "workspace/" + trail[1] and item.get("sha256") == secret
                    for item in run.get("artifacts", [])
                )
            ):
                reasons.append("registered_artifact_sha256")
            elif verified_pin and isinstance(value, str) and "datadog-api-client-rust" in value:
                reasons.append("verified_dependency_git_revision")
            else:
                # A token with the same value anywhere outside the exact proven
                # property invalidates the exemption. No blanket40/64hex allow.
                return None
    return "+".join(sorted(set(reasons))) if reasons else None


def _inspect(root: Path, paths: list[Path], scanner: _Scanner, known=()) -> list[_Finding]:
    findings = scanner.scan(root)
    forms = {secret: _secret_forms(secret) for secret in known}
    for path in paths:
        data = _read(path)
        binary = _text(data) is None
        if binary:
            findings.extend(scanner.scan(root, binary=path))
        findings.extend(
            _Finding(path.relative_to(root).as_posix(), "known-secret-copy", secret, binary=binary)
            for secret, encodings in forms.items()
            if any(form in data for form in encodings)
        )
        _, values, count = _structured(data, path)
        # One finding per field; extracted values are never included in reports.
        findings.extend(
            _Finding(path.relative_to(root).as_posix(), "structured-secret-field", value)
            for value in values
        )
        if count and not values:
            findings.append(
                _Finding(path.relative_to(root).as_posix(), "structured-secret-field", "")
            )
    cache, benign, retained = {}, Counter(), []
    for finding in findings:
        key = (finding.path, finding.rule, finding.secret)
        if key not in cache:
            cache[key] = _benign_reason(root, finding)
        reason = cache[key]
        if reason:
            benign[(finding.path, finding.rule, reason)] += 1
        else:
            retained.append(finding)
    scanner.benign = [
        {"path": path, "rule": rule, "reason": reason, "count": count}
        for (path, rule, reason), count in sorted(benign.items())
    ]
    return retained


def scan_tree(root: Path, *, known=()) -> dict:
    """Read-only scan; safe operational failures raise ``SecretScanError``.

    ``known`` adds exact values, such as this shell's credentials, to look for in every file.
    """
    root, paths = _inventory(root)
    report = _report()
    with _Scanner(root) as scanner:
        findings = _inspect(root, paths, scanner, known)
    secrets = {item.secret for item in findings if item.secret} | set(known)
    report.update(
        clean=not findings,
        findings=_summary(findings, secrets),
        files_scanned=len(paths),
        passes=1,
        benign_filtered=scanner.benign,
    )
    return report


def redact_tree(root: Path, *, known=()) -> dict:
    """Rewrite only the supplied export copy; unresolved findings mean clean=False.

    ``known`` seeds exact values to remove everywhere, such as this shell's credentials. A binary
    file in a run's workspace that holds a secret cannot be rewritten safely, so it is deleted from
    the copy and listed under ``omitted``. Other binary, encoded, or archived findings still block.
    """
    root, paths = _inventory(root)
    report = _report()
    report["omitted"] = []
    changes: dict[str, dict] = {}
    secrets: set[str] = {secret for secret in known if secret and secret != MASK}
    omitted: set[str] = set()

    def omit(relative: str) -> None:
        try:
            (root / relative).unlink()
        except OSError:
            raise SecretScanError("export_rewrite_failed") from None
        paths.remove(root / relative)
        omitted.add(relative)
        report["omitted"].append(
            {
                "path": _safe_path(relative, secrets),
                "reason": "Binary workspace file held a secret, so it was left out of publication",
            }
        )

    def save(path, before, after, rules, count):
        if before == after:
            return
        relative = path.relative_to(root).as_posix()
        _replace(path, before, after)
        entry = changes.setdefault(
            relative,
            {
                "path": relative,
                "rules": set(),
                "count": 0,
                "original_sha256": _digest(before),
                "sha256": "",
            },
        )
        entry["rules"].update(rules)
        entry["count"] += count
        entry["sha256"] = _digest(after)

    with _Scanner(root) as scanner:
        for attempt in range(1, MAX_PASSES + 1):
            report["passes"] = attempt
            # Remove whole known credential fields before interpreting encoded values.
            for path in paths:
                before = _read(path)
                after, values, count = _structured(before, path)
                secrets.update(value for value in values if _learnable_structural_value(value))
                save(path, before, after, {"structured-secret-field"}, count)
            findings = _inspect(root, paths, scanner, known)
            secrets.update(item.secret for item in findings if item.secret and item.secret != MASK)
            changed = False
            for item in findings:
                if (
                    item.binary
                    and item.path not in omitted
                    and _omittable(item.path)
                    and (root / item.path).is_file()
                ):
                    omit(item.path)
                    changed = True
            findings = [item for item in findings if item.path not in omitted]
            blocked = [
                item
                for item in findings
                if item.encoded or item.binary or not (root / item.path).is_file()
            ]
            if blocked:
                report["errors"] = [
                    {
                        "code": "encoded_binary_or_archived_finding",
                        "path": _safe_path(item.path, secrets),
                    }
                    for item in blocked
                ]
                break
            patterns = {}
            for secret in secrets:
                rules = {item.rule for item in findings if item.secret == secret}
                for form in _secret_forms(secret):
                    patterns[form] = rules or {"known-secret-copy"}
            for path in list(paths):
                before = _read(path)
                transformed, json_count = _json_literals(before, path, secrets)
                if transformed != before:
                    save(path, before, transformed, {"known-secret-json-copy"}, json_count)
                    changed = True
                    before = transformed
                relevant = [pattern for pattern in patterns if pattern in before]
                if not relevant:
                    continue
                if _text(before) is None:
                    relative = path.relative_to(root).as_posix()
                    if _omittable(relative):
                        omit(relative)
                        changed = True
                        continue
                    findings.append(_Finding(relative, "known-secret-in-binary", "", binary=True))
                    report["errors"] = [{"code": "binary_secret_copy", "path": relative}]
                    blocked = findings[-1:]
                    break
                after, count, rules = before, 0, set()
                for pattern in sorted(relevant, key=len, reverse=True):
                    after, occurrences = _literal_replace(after, pattern)
                    if occurrences:
                        count += occurrences
                        rules.update(patterns[pattern])
                if after != before:
                    save(path, before, after, rules, count)
                    changed = True
            if blocked:
                break
            if not changed:
                report["clean"] = not findings
                break
        else:
            findings = _inspect(root, paths, scanner, known)
            report["errors"] = [{"code": "redaction_pass_limit"}]
        if report["clean"]:
            # No successful write, invocation or intermediate pass is a clean proof.
            findings = _inspect(root, paths, scanner, known)
            report["clean"] = not findings
    report["findings"] = _summary(findings, secrets)
    report["benign_filtered"] = scanner.benign
    report["files_scanned"] = len(paths)
    report["redactions"] = [
        {**item, "path": _safe_path(item["path"], secrets), "rules": sorted(item["rules"])}
        for item in changes.values()
    ]
    return report
