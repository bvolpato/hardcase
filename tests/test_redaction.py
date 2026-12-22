from __future__ import annotations

import base64
import hashlib
import json
import secrets
import shutil
import string
import subprocess

import pytest

from hc import redaction


def canary() -> str:
    # Generated non-real canaries, never a committed credential-shaped literal.
    return (
        "gh"
        + "p_"
        + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))
    )


class QuietScanner:
    def __init__(self, root):
        self.root = root

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def scan(self, root, *, binary=None):
        return []


def test_structural_credentials_without_scanner_matches_preserve_telemetry(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    owner, api, header = ("opaque-" + secrets.token_hex(12) for _ in range(3))
    data = {
        "owner_token": owner,
        "auth": {"password": "weak"},
        "environment": {"OPENAI_API_KEY": api, "MODEL": "gpt-5.4", "MAX_TOKENS": 1234},
        "headers": [{"name": "Authorization", "value": header}],
        "env": ["API_TOKEN=" + api, "MODEL=gpt-5.4"],
        "usage": {"input_tokens": 1234, "output_tokens": 56, "token": 7, "token_budget": 90},
        "model": "secret-token-quality-model",
        "status": "completed",
        "native": json.dumps({"access_token": api, "cost": 1.25}),
    }
    file = tmp_path / "run.json"
    file.write_text(json.dumps(data))
    original = file.read_bytes()
    scanned = redaction.scan_tree(tmp_path)
    assert not scanned["clean"] and file.read_bytes() == original
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] and report["findings"] == []
    result = json.loads(file.read_bytes())
    assert result["usage"] == data["usage"]
    assert (result["model"], result["status"]) == (data["model"], data["status"])
    assert result["environment"]["MODEL"] == "gpt-5.4"
    assert result["environment"]["MAX_TOKENS"] == 1234
    assert result["owner_token"] == redaction.MASK
    assert result["auth"] == {"password": redaction.MASK}
    assert result["headers"][0]["value"] == redaction.MASK
    assert result["env"] == ["API_TOKEN=" + redaction.MASK, "MODEL=gpt-5.4"]
    assert json.loads(result["native"])["cost"] == 1.25
    assert report["redactions"][0]["original_sha256"] == hashlib.sha256(original).hexdigest()
    assert report["redactions"][0]["sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()
    assert all(value not in json.dumps(report) for value in (owner, api, header))
    assert redaction.redact_tree(tmp_path)["redactions"] == []


def test_auth_descriptors_and_symbolic_refs_do_not_poison_global_redaction(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    credential = "opaque-" + secrets.token_hex(16)
    config = {
        "authentication": {
            "type": "oauth",
            "host": "api.datadoghq.com",
            "token_env": "DD_API_KEY",
            "access_token": credential,
        },
        "auth": "oauth",
        "api_key": "${DD_API_KEY}",
        "headers": [{"name": "Authorization", "value": "Bearer ${{ secrets.DD_API_KEY }}"}],
        "environment": {"DD_API_KEY": "${{ secrets.DD_API_KEY }}"},
        "env": ["DD_API_KEY=$DD_API_KEY"],
        "password": "password",
        "token": "api.datadoghq.com",
        "predictions": [{"token": "a", "probability": 0.2}],
        "credentials": {"token": "a", "probability": 0.2},
    }
    descriptor = tmp_path / "descriptor.json"
    descriptor.write_text(json.dumps(config))
    source = tmp_path / "config.rs"
    original = b'const HOST: &str = "api.datadoghq.com";\nlet url = "https://api.datadoghq.com/api/v2";\nlet token = env!("DD_API_KEY");\nlet scheme = "oauth";\nlet label = "password";\n'
    source.write_bytes(original)
    copy = tmp_path / "credential-copy.rs"
    copy.write_text('let credential = "' + credential + '";\n')
    report = redaction.redact_tree(tmp_path)
    assert report["clean"]
    assert source.read_bytes() == original
    result = json.loads(descriptor.read_text())
    assert result["authentication"] == {**config["authentication"], "access_token": redaction.MASK}
    for key in ("auth", "api_key", "headers", "environment", "env"):
        assert result[key] == config[key]
    assert result["password"] == result["token"] == redaction.MASK
    assert result["predictions"] == config["predictions"]
    assert result["credentials"] == {"token": redaction.MASK, "probability": 0.2}
    assert credential not in copy.read_text()
    assert "config.rs" not in {item["path"] for item in report["redactions"]}


def test_fake_values_and_commands_are_masked_without_poisoning_other_files(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    capture = tmp_path / "captures.json"
    capture.write_text(
        json.dumps({"env": {"DD_API_KEY": "synthetic"}, "auth": {"oauth": "pup auth login"}})
    )
    guide = tmp_path / "guide.md"
    original = b"Run pup auth login, then load synthetic-profiles.js.\n"
    guide.write_bytes(original)
    report = redaction.redact_tree(tmp_path)
    assert report["clean"]
    assert guide.read_bytes() == original
    result = json.loads(capture.read_text())
    assert result["env"]["DD_API_KEY"] == result["auth"]["oauth"] == redaction.MASK


@pytest.mark.parametrize("kind", ["authorization_header", "auth", "password"])
def test_sensitive_list_primitives_are_not_lost_by_structural_recursion(
    tmp_path, monkeypatch, kind
):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    credential = "opaque-" + secrets.token_hex(16)
    if kind == "authorization_header":
        value = {"headers": {"Authorization": ["Bearer " + credential]}}
        expected = {"headers": {"Authorization": [redaction.MASK]}}
    elif kind == "auth":
        value = {"auth": ["opaque-user-" + secrets.token_hex(8), credential]}
        expected = {"auth": [redaction.MASK, redaction.MASK]}
    else:
        value = {"password": [[credential], {"token": "a", "probability": 0.2}]}
        expected = {"password": [[redaction.MASK], {"token": redaction.MASK, "probability": 0.2}]}
    file = tmp_path / "record.json"
    file.write_text(json.dumps(value))
    assert redaction.scan_tree(tmp_path)["clean"] is False
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] is True
    assert json.loads(file.read_text()) == expected
    assert credential not in json.dumps(report)


def test_sensitive_lists_preserve_descriptors_refs_and_public_source_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    credential = "opaque-" + secrets.token_hex(16)
    descriptor = {"type": "oauth", "host": "api.datadoghq.com", "token_env": "DD_API_KEY"}
    document = {
        "authentication": [
            descriptor,
            "oauth",
            "${DD_API_KEY}",
            "${{ secrets.DD_API_KEY }}",
            {"token": "a", "probability": 0.2},
            credential,
        ]
    }
    record = tmp_path / "descriptor.json"
    record.write_text(json.dumps(document))
    source = tmp_path / "config.rs"
    original = b'let host = "https://api.datadoghq.com/api/v2"; let key = env!("DD_API_KEY");'
    source.write_bytes(original)
    report = redaction.redact_tree(tmp_path)
    assert report["clean"]
    result = json.loads(record.read_text())["authentication"]
    assert result[:4] == document["authentication"][:4]
    assert result[4] == {"token": redaction.MASK, "probability": 0.2}
    assert result[5] == redaction.MASK
    assert source.read_bytes() == original


def test_jsonl_sanitizes_valid_rows_without_destroying_truncated_native_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    secret = "opaque-" + secrets.token_hex(12)
    file = tmp_path / "events.jsonl"
    file.write_text(json.dumps({"password": secret, "tokens": 22}) + '\n{"unfinished":\n')
    report = redaction.redact_tree(tmp_path)
    lines = file.read_text().splitlines()
    assert report["clean"]
    assert json.loads(lines[0]) == {"password": redaction.MASK, "tokens": 22}
    assert lines[1] == '{"unfinished":'


def test_proxy_identities_userinfo_and_plain_env_dump_are_sanitized(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    identity = "srt" + "." + secrets.token_urlsafe(24)
    password = secrets.token_urlsafe(24)
    dump = (
        "CLOUDSDK_PROXY_USERNAME="
        + identity
        + "\nCLOUDSDK_PROXY_PASSWORD="
        + password
        + "\nHTTPS_PROXY=http://"
        + identity
        + ":"
        + password
        + "@proxy.example:123\nMODEL=gpt-5.4\n"
    )
    (tmp_path / "events.jsonl").write_text(json.dumps({"text": dump, "input_tokens": 123}) + "\n")
    (tmp_path / "stdout.log").write_text(dump)
    (tmp_path / "link.txt").write_text(
        "https://" + identity + ":" + password + "@proxy.example/path"
    )
    assert not redaction.scan_tree(tmp_path)["clean"]
    report = redaction.redact_tree(tmp_path)
    assert report["clean"]
    assert all(
        identity not in path.read_text() and password not in path.read_text()
        for path in tmp_path.iterdir()
    )
    assert json.loads((tmp_path / "events.jsonl").read_text())["input_tokens"] == 123
    assert "MODEL=gpt-5.4" in (tmp_path / "stdout.log").read_text()
    assert (tmp_path / "link.txt").read_text() == "https://redacted@proxy.example/path"


def test_claude_client_data_link_is_private_in_exported_tool_output(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    name = "CLAUDE_CODE_CLIENT_DATA_URL"
    link = "https://example.invalid/private/config.json"
    log = tmp_path / "events.jsonl"
    log.write_text(json.dumps({"output": f"MODEL=test\n{name}={link}\n", "env": {name: link}}))

    assert not redaction.scan_tree(tmp_path)["clean"]
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] and link not in json.dumps(report)
    assert json.loads(log.read_text()) == {
        "output": f"MODEL=test\n{name}={redaction.MASK}\n",
        "env": {name: redaction.MASK},
    }


def test_nonjson_prefixed_tool_output_still_filters_semantic_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    identity = "srt" + "." + secrets.token_urlsafe(24)
    username = "opaque-" + secrets.token_hex(12)
    ordinary = "[INFO] model=gpt-5.4 tokens=100"
    messages = [
        {"text": "[INFO] " + identity},
        {"text": "[stderr]\nCLOUDSDK_PROXY_USERNAME=" + username},
        {"text": "{progress: pending} " + identity},
        {"text": ordinary, "input_tokens": 100},
    ]
    file = tmp_path / "events.jsonl"
    file.write_text("\n".join(json.dumps(item) for item in messages) + "\n")
    # QuietScanner deliberately recognizes nothing: this is the independent
    # semantic filter's obligation, including invalid nested-JSON prefixes.
    assert redaction.scan_tree(tmp_path)["clean"] is False
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] is True
    result = [json.loads(line) for line in file.read_text().splitlines()]
    assert result == [
        {"text": "[INFO] " + redaction.MASK},
        {"text": "[stderr]\nCLOUDSDK_PROXY_USERNAME=" + redaction.MASK},
        {"text": "{progress: pending} " + redaction.MASK},
        {"text": ordinary, "input_tokens": 100},
    ]
    assert all(value not in json.dumps(report) for value in (identity, username))


def test_public_git_userinfo_template_survives_escaped_layers_but_credentials_do_not(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    template = 'git push "https://x-access-token:${HOMEBREW_TAP_TOKEN}@github.com/example/repo"'
    html = tmp_path / "ivygrep.html"
    original_html = ("<script>const source=" + json.dumps(template) + ";</script>").encode()
    html.write_bytes(original_html)
    nested = tmp_path / "reference.jsonl"
    original_nested = (json.dumps({"text": json.dumps({"workflow": template})}) + "\n").encode()
    nested.write_bytes(original_nested)
    assert redaction.scan_tree(tmp_path)["clean"] is True
    assert redaction.redact_tree(tmp_path)["clean"] is True
    assert html.read_bytes() == original_html and nested.read_bytes() == original_nested

    password = "opaque-" + secrets.token_hex(16)
    username = "srt" + "." + secrets.token_urlsafe(20)
    actual = tmp_path / "actual.json"
    actual.write_text(
        json.dumps(
            {
                "literal": "https://x-access-token:" + password + "@github.com/example/repo",
                "identity": "https://" + username + ":${HOMEBREW_TAP_TOKEN}@proxy.example",
                "mixed": "https://x-access-token:literal${HOMEBREW_TAP_TOKEN}@github.com/example/repo",
                "bare": "https://x-access-token:HOMEBREW_TAP_TOKEN@github.com/example/repo",
            }
        )
    )
    assert redaction.scan_tree(tmp_path)["clean"] is False
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] is True
    result = json.loads(actual.read_text())
    assert all(value.startswith("https://redacted@") for value in result.values())
    assert html.read_bytes() == original_html and nested.read_bytes() == original_nested
    assert all(value not in json.dumps(report) for value in (password, username))


def test_reviewed_env_templates_keep_quotes_neighbors_and_rust_delimiters(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    samples = {
        "README.md": 'export DD_API_KEY="key" DD_APP_KEY="key" DD_SITE="datadoghq.com"\nexport DD_API_KEY="your-datadog-api-key" DD_APP_KEY="your-app-key" pup query --format json\n',
        "install.rs": 'format!("Set a token:\\n\\\nGH_TOKEN=<token> pup app install {owner}/{repo} --entry <path>" );\nexport GH_TOKEN=<token>\\n\\n\\\n',
        "escaped.txt": 'DD_API_KEY=\\"key\\" DD_APP_KEY=\\"your-app-key\\" pup command --flag\nexport DD_APP_KEY="<key-value-shown-above>"\n',
    }
    for name, text in samples.items():
        (tmp_path / name).write_text(text)
    report = redaction.redact_tree(tmp_path)
    assert report["clean"]
    assert all((tmp_path / name).read_text() == text for name, text in samples.items())


def test_env_literal_values_redact_without_consuming_shell_quotes_or_tail(tmp_path, monkeypatch):
    import shlex

    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    api, app = ("opaque-" + secrets.token_hex(16) for _ in range(2))
    line = (
        f'export DD_API_KEY="{api}" DD_APP_KEY=\'{app}\' DD_SITE="datadoghq.com" pup query --flag\n'
    )
    path = tmp_path / "environment.txt"
    path.write_text(line)
    copied = tmp_path / "copies.txt"
    copied.write_text(api + "\n" + app)
    report = redaction.redact_tree(tmp_path)
    assert report["clean"]
    expected = f'export DD_API_KEY="{redaction.MASK}" DD_APP_KEY=\'{redaction.MASK}\' DD_SITE="datadoghq.com" pup query --flag\n'
    assert path.read_text() == expected
    assert shlex.split(path.read_text()) == [
        "export",
        "DD_API_KEY=" + redaction.MASK,
        "DD_APP_KEY=" + redaction.MASK,
        "DD_SITE=datadoghq.com",
        "pup",
        "query",
        "--flag",
    ]
    assert copied.read_text() == redaction.MASK + "\n" + redaction.MASK


def test_snapshot_type_sentinels_and_install_auth_policy_are_not_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    snapshot = tmp_path / "workspace/tests/snapshots/agent_schema__agent.json"
    snapshot.parent.mkdir(parents=True)
    value = {
        "auth": {"oauth": "str"},
        "data": {
            "accounts": [{}, {"access_key_id": "str"}],
            "orgs": [{}, {"billing": {"token": "str"}}],
        },
    }
    original = json.dumps(value).encode()
    snapshot.write_bytes(original)
    policy = tmp_path / "marketplace.json"
    policy_bytes = b'{"plugins":[{"policy":{"authentication":"ON_INSTALL"}}]}'
    policy.write_bytes(policy_bytes)
    report = redaction.redact_tree(tmp_path)
    assert (
        report["clean"]
        and snapshot.read_bytes() == original
        and policy.read_bytes() == policy_bytes
    )
    credential = "opaque-" + secrets.token_hex(16)
    value["auth"]["access_token"] = credential
    snapshot.write_text(json.dumps(value))
    (tmp_path / "runtime.json").write_text(json.dumps({"access_token": "str"}))
    report = redaction.redact_tree(tmp_path)
    assert report["clean"]
    changed = json.loads(snapshot.read_text())
    assert changed["auth"] == {"oauth": "str", "access_token": redaction.MASK}
    assert json.loads((tmp_path / "runtime.json").read_text())["access_token"] == redaction.MASK


def test_reviewed_rust_authority_confusion_fixture_has_exact_hash_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    source = b'#[cfg(test)]\nfn test_targets_configured_host(){let u="https://api.datadoghq.com@evil.example/api/v2/api_keys";}\n'
    file = tmp_path / "workspace/src/commands/api.rs"
    file.parent.mkdir(parents=True)
    file.write_bytes(source)
    monkeypatch.setattr(
        redaction, "_API_RS_FIXTURE_SHA256", hashlib.sha256(source).hexdigest(), raising=False
    )
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] and file.read_bytes() == source
    # The same hostname-shaped userinfo elsewhere is not automatically safe.
    other = tmp_path / "unreviewed.txt"
    other.write_bytes(source)
    assert not redaction.scan_tree(tmp_path)["clean"]
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] and file.read_bytes() == source
    assert "https://redacted@evil.example/" in other.read_text()


def test_known_secret_copies_with_ascii_unicode_escapes(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    value = "opaque-" + secrets.token_hex(8)
    (tmp_path / "owner.json").write_text(json.dumps({"owner_token": value}))
    encoded = "".join(f"\\u{ord(char):04x}" for char in value)
    (tmp_path / "copy.json").write_text('{"text":"' + encoded + '","tokens":17}')
    report = redaction.redact_tree(tmp_path)
    assert report["clean"]
    assert json.loads((tmp_path / "copy.json").read_text()) == {
        "text": redaction.MASK,
        "tokens": 17,
    }


def test_existing_redaction_markers_are_not_recursively_rewritten(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    file = tmp_path / "state.json"
    file.write_text(json.dumps({"api_key": "REDACTED", "already": redaction.MASK}))
    result = redaction.redact_tree(tmp_path)
    assert result["clean"]
    assert json.loads(file.read_text()) == {"api_key": redaction.MASK, "already": redaction.MASK}
    assert redaction.redact_tree(tmp_path)["redactions"] == []


def test_native_git_snapshot_filter_does_not_allow_other_hex_token_contexts(tmp_path, monkeypatch):
    revision = secrets.token_hex(20)
    file = tmp_path / "events.jsonl"
    event = {"type": "step_start", "part": {"type": "step-start", "snapshot": revision}}
    file.write_text(json.dumps(event) + "\n")

    class Scanner(QuietScanner):
        def scan(self, root, *, binary=None):
            if revision in file.read_text():
                return [redaction._Finding("events.jsonl", "sourcegraph-access-token", revision)]
            return []

    monkeypatch.setattr(redaction, "_Scanner", Scanner)
    original = file.read_bytes()
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] and report["redactions"] == [] and file.read_bytes() == original
    assert report["benign_filtered"][0]["reason"] == "native_opencode_git_snapshot"
    event["other"] = revision
    file.write_text(json.dumps(event) + "\n")
    assert not redaction.scan_tree(tmp_path)["clean"]
    redacted = redaction.redact_tree(tmp_path)
    assert redacted["clean"] and revision not in file.read_text()


def test_repository_revision_is_preserved_but_secret_elsewhere_is_not(tmp_path, monkeypatch):
    revision = secrets.token_hex(20)
    file = tmp_path / "run.json"
    file.write_text(json.dumps({"provenance": {"repository": {"revision": revision}}}))

    class Scanner(QuietScanner):
        def scan(self, root, *, binary=None):
            return (
                [redaction._Finding("run.json", "sourcegraph-access-token", revision)]
                if revision in file.read_text()
                else []
            )

    monkeypatch.setattr(redaction, "_Scanner", Scanner)
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] and report["redactions"] == []
    assert report["benign_filtered"][0]["reason"] == "repository_git_revision"


def test_verified_storage_namespace_filter_is_bound_to_exact_bytes(tmp_path, monkeypatch):
    value = "local-storage-fixture"
    source = f'const STORAGE_KEY="{value}";localStorage.getItem(STORAGE_KEY);localStorage.setItem(STORAGE_KEY,"x");'
    file = tmp_path / "artifacts/workspace/assets/pace.js"
    file.parent.mkdir(parents=True)
    file.write_text(source)
    monkeypatch.setattr(redaction, "_PACE_SHA256", hashlib.sha256(file.read_bytes()).hexdigest())

    class Scanner(QuietScanner):
        def scan(self, root, *, binary=None):
            return [redaction._Finding(file.relative_to(root).as_posix(), "generic-api-key", value)]

    monkeypatch.setattr(redaction, "_Scanner", Scanner)
    report = redaction.scan_tree(tmp_path)
    assert (
        report["clean"]
        and report["benign_filtered"][0]["reason"] == "verified_local_storage_namespace"
    )
    file.write_text(source + "\n// changed bytes\n")
    assert not redaction.scan_tree(tmp_path)["clean"]


def test_registered_qa_hash_requires_the_exact_artifact_path(tmp_path, monkeypatch):
    digest = secrets.token_hex(32)
    (tmp_path / "run.json").write_text(
        json.dumps({"artifacts": [{"path": "workspace/shinbone/auth.py", "sha256": digest}]})
    )
    file = tmp_path / "evidence/independent-qa/review/report.json"
    file.parent.mkdir(parents=True)
    file.write_text(json.dumps({"source_hashes_before": {"shinbone/auth.py": digest}}))

    class Scanner(QuietScanner):
        def scan(self, root, *, binary=None):
            return [
                redaction._Finding(file.relative_to(root).as_posix(), "generic-api-key", digest)
            ]

    monkeypatch.setattr(redaction, "_Scanner", Scanner)
    assert redaction.scan_tree(tmp_path)["clean"]
    file.write_text(json.dumps({"source_hashes_before": {"unregistered/auth.py": digest}}))
    assert not redaction.scan_tree(tmp_path)["clean"]


def test_keyboard_summary_requires_native_synthetic_counterpart(tmp_path, monkeypatch):
    value = "WASD/arrows Space Shift Escape F1"
    text = "Session summary\nKeys: " + value + "\n"
    (tmp_path / "events.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "isSynthetic": True,
                "message": {"content": [{"type": "text", "text": text}]},
            }
        )
        + "\n"
    )
    file = tmp_path / "run.json"
    file.write_text(json.dumps({"messages": [{"text": text}]}))

    class Scanner(QuietScanner):
        def scan(self, root, *, binary=None):
            return [redaction._Finding("run.json", "generic-api-key", value)]

    monkeypatch.setattr(redaction, "_Scanner", Scanner)
    assert redaction.scan_tree(tmp_path)["clean"]
    (tmp_path / "events.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "isSynthetic": False,
                "message": {"content": [{"type": "text", "text": text}]},
            }
        )
        + "\n"
    )
    assert not redaction.scan_tree(tmp_path)["clean"]


def test_literal_and_json_escaped_secret_copies_are_removed_and_rescanned(tmp_path, monkeypatch):
    secret = "opaque-" + secrets.token_hex(8) + '"line\nslash/é'

    class Scanner(QuietScanner):
        def scan(self, root, *, binary=None):
            if secret.encode() in (root / "plain.txt").read_bytes():
                return [redaction._Finding("plain.txt", "synthetic-rule", secret)]
            return []

    monkeypatch.setattr(redaction, "_Scanner", Scanner)
    (tmp_path / "plain.txt").write_text("value=" + secret)
    (tmp_path / "copy.json").write_text(json.dumps({"message": secret, "usage": 42}))
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] and len(report["redactions"]) == 2
    assert secret not in (tmp_path / "plain.txt").read_text()
    assert json.loads((tmp_path / "copy.json").read_text()) == {
        "message": redaction.MASK,
        "usage": 42,
    }
    assert secret not in json.dumps(report)


@pytest.mark.parametrize("kind", ["encoded", "binary"])
def test_unrewritable_findings_fail_closed_without_leaking_values(
    tmp_path, monkeypatch, capsys, kind
):
    secret = canary()
    body = base64.b64encode(secret.encode()) if kind == "encoded" else b"\x00" + secret.encode()
    file = tmp_path / "payload.bin"
    file.write_bytes(body)

    class Scanner(QuietScanner):
        def scan(self, root, *, binary=None):
            return [
                redaction._Finding(
                    "payload.bin", "synthetic-rule", secret, kind == "encoded", kind == "binary"
                )
            ]

    monkeypatch.setattr(redaction, "_Scanner", Scanner)
    result = redaction.redact_tree(tmp_path)
    assert not result["clean"] and result["findings"]
    assert file.read_bytes() == body and result["redactions"] == []
    assert secret not in json.dumps(result)
    assert capsys.readouterr() == ("", "")


def test_redaction_refuses_to_break_originally_valid_json(tmp_path, monkeypatch):
    original = b'{"count": 1234}'
    file = tmp_path / "data.json"
    file.write_bytes(original)

    class Scanner(QuietScanner):
        def scan(self, root, *, binary=None):
            return [redaction._Finding("data.json", "synthetic-rule", "1234")]

    monkeypatch.setattr(redaction, "_Scanner", Scanner)
    with pytest.raises(redaction.SecretScanError) as caught:
        redaction.redact_tree(tmp_path)
    assert not caught.value.report["clean"]
    assert file.read_bytes() == original


def test_scanner_failures_never_surface_untrusted_diagnostics(tmp_path, monkeypatch, capsys):
    secret = canary()
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gitleaks")

    def process(args, **kwargs):
        # The scanner's streams are captured, never inherited by the operator's terminal.
        assert kwargs.get("capture_output") is True
        if args[-1] == "version":
            return subprocess.CompletedProcess(args, 0, redaction.VERSION.encode(), b"")
        return subprocess.CompletedProcess(args, 3, secret.encode(), ("failure " + secret).encode())

    monkeypatch.setattr(subprocess, "run", process)
    with pytest.raises(redaction.SecretScanError) as caught:
        redaction.scan_tree(tmp_path)
    assert secret not in str(caught.value) + json.dumps(caught.value.report)
    assert capsys.readouterr() == ("", "")


def test_timeout_has_only_a_safe_error_code(tmp_path, monkeypatch):
    secret = canary()
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gitleaks")

    def process(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 300, output=secret.encode(), stderr=secret.encode())

    monkeypatch.setattr(subprocess, "run", process)
    with pytest.raises(redaction.SecretScanError, match="scanner_timeout") as caught:
        redaction.scan_tree(tmp_path)
    assert secret not in str(caught.value) + json.dumps(caught.value.report)


def test_symlinks_are_not_followed(tmp_path):
    (tmp_path / "outside").symlink_to(tmp_path.parent, target_is_directory=True)
    with pytest.raises(redaction.SecretScanError, match="symlink_in_export"):
        redaction.scan_tree(tmp_path)


def test_safe_relative_aliases_preserve_links_and_scan_real_targets_once(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    (tmp_path / "assets").mkdir()
    (tmp_path / "docs").mkdir()
    target = tmp_path / "assets/state.json"
    token = "opaque-" + secrets.token_hex(12)
    target.write_text(json.dumps({"owner_token": token, "input_tokens": 12}))
    (tmp_path / "docs/assets").symlink_to("../assets", target_is_directory=True)
    (tmp_path / "AGENTS.md").symlink_to("assets/state.json")
    (tmp_path / "alias.md").symlink_to("AGENTS.md")
    links = {
        path: path.readlink()
        for path in [tmp_path / "docs/assets", tmp_path / "AGENTS.md", tmp_path / "alias.md"]
    }
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] and report["files_scanned"] == 1
    assert len(report["redactions"]) == 1
    assert json.loads(target.read_text()) == {"owner_token": redaction.MASK, "input_tokens": 12}
    assert all(path.is_symlink() and path.readlink() == value for path, value in links.items())
    assert (tmp_path / "alias.md").read_bytes() == target.read_bytes()


@pytest.mark.parametrize(
    "kind",
    [
        "absolute_inside",
        "relative_escape",
        "dangling",
        "link_cycle",
        "directory_cycle",
        "parent_cycle",
        "nonregular",
    ],
)
def test_unsafe_symlink_forms_fail_closed(tmp_path, kind):
    (tmp_path / "target.txt").write_text("safe")
    if kind == "absolute_inside":
        (tmp_path / "alias").symlink_to(tmp_path / "target.txt")
    elif kind == "relative_escape":
        (tmp_path / "alias").symlink_to("../outside")
    elif kind == "dangling":
        (tmp_path / "alias").symlink_to("missing")
    elif kind == "link_cycle":
        (tmp_path / "a").symlink_to("b")
        (tmp_path / "b").symlink_to("a")
    elif kind == "directory_cycle":
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        (tmp_path / "a/to-b").symlink_to("../b", target_is_directory=True)
        (tmp_path / "b/to-a").symlink_to("../a", target_is_directory=True)
    elif kind == "parent_cycle":
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs/parent").symlink_to("..", target_is_directory=True)
    else:
        import os

        os.mkfifo(tmp_path / "fifo")
        (tmp_path / "alias").symlink_to("fifo")
    with pytest.raises(redaction.SecretScanError) as caught:
        redaction.scan_tree(tmp_path)
    assert caught.value.report["clean"] is False and caught.value.report["passes"] == 0


@pytest.mark.skipif(not shutil.which("gitleaks"), reason="Optional installed Gitleaks integration")
def test_real_scanner_sanitizes_target_without_following_safe_alias(tmp_path):
    secret = canary()
    target = tmp_path / "target.txt"
    target.write_text("credential=" + secret)
    (tmp_path / "alias.txt").symlink_to("target.txt")
    report = redaction.redact_tree(tmp_path)
    assert report["clean"] and report["files_scanned"] == 1
    assert len(report["redactions"]) == 1
    assert secret not in target.read_text()
    assert (tmp_path / "alias.txt").is_symlink()
    assert (tmp_path / "alias.txt").read_bytes() == target.read_bytes()


@pytest.mark.skipif(not shutil.which("gitleaks"), reason="Optional installed Gitleaks integration")
def test_real_scanner_ignores_candidate_bypasses_and_cleans_canaries(tmp_path, monkeypatch, capsys):
    secret = canary()
    (tmp_path / ".gitleaks.toml").write_text('[allowlist]\nregexes=[".*"]\n')
    (tmp_path / ".gitleaksignore").write_text("*\n")
    monkeypatch.setenv("GITLEAKS_CONFIG_TOML", '[allowlist]\nregexes=[".*"]\n')
    file = tmp_path / "credential.txt"
    file.write_text("credential=" + secret + " # gitleaks:allow\n")
    before = redaction.scan_tree(tmp_path)
    assert not before["clean"]
    after = redaction.redact_tree(tmp_path)
    assert after["clean"] and secret not in file.read_text()
    assert after["redactions"] and after["passes"] >= 2
    assert redaction.scan_tree(tmp_path)["clean"]
    assert secret not in json.dumps(before) + json.dumps(after)
    assert capsys.readouterr() == ("", "")


@pytest.mark.skipif(not shutil.which("gitleaks"), reason="Optional installed Gitleaks integration")
@pytest.mark.parametrize("encoded", [False, True])
def test_real_scanner_finds_binary_and_encoded_payloads(tmp_path, encoded):
    secret = canary()
    content = (
        base64.b64encode(("credential=" + secret).encode())
        if encoded
        else b"\0credential=" + secret.encode() + b"\0"
    )
    file = tmp_path / ("encoded.txt" if encoded else "payload.bin")
    file.write_bytes(content)
    report = redaction.redact_tree(tmp_path)
    assert not report["clean"] and report["findings"]
    assert file.read_bytes() == content
    assert secret not in json.dumps(report)


def test_operator_credentials_are_removed_even_without_a_scanner_match(tmp_path, monkeypatch):
    # A custom provider run printed its environment, and not every key matches a scanner rule.
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    secret = "opaque-" + secrets.token_hex(16)
    environment = {
        "PROVIDER_API_KEY": secret,
        "SSH_AUTH_SOCK": "/private/tmp/launchd-1/Listeners",
        "TERM_SESSION_ID": "w0t0p0:" + secrets.token_hex(16).upper(),
        "HOME": "/Users/operator",
    }
    known = redaction.known_secrets(environment)
    assert known == {secret}
    transcript = tmp_path / "runs" / "example" / "model" / "run-1" / "events.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"output": f"printed {secret} into the log"}) + "\n")
    assert not redaction.scan_tree(tmp_path, known=known)["clean"]
    report = redaction.redact_tree(tmp_path, known=known)
    assert report["clean"]
    assert secret not in transcript.read_text()
    assert secret not in json.dumps(report)


def test_a_binary_workspace_copy_with_a_secret_is_omitted_but_an_archived_copy_blocks(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(redaction, "_Scanner", QuietScanner)
    secret = "opaque-" + secrets.token_hex(16)
    run = tmp_path / "runs" / "08_shinbone" / "model" / "run-1"
    database = run / "workspace" / "data" / "shinbone.sqlite3"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"SQLite format 3\0" + secret.encode() + b"\0")
    report = redaction.redact_tree(tmp_path, known={secret})
    assert report["clean"] and not database.exists()
    assert [item["path"] for item in report["omitted"]] == [
        "runs/08_shinbone/model/run-1/workspace/data/shinbone.sqlite3"
    ]
    # A registered artifact must stay intact, so its secret blocks publication instead.
    archived = run / "artifacts" / "workspace" / "data" / "shinbone.sqlite3"
    archived.parent.mkdir(parents=True)
    archived.write_bytes(b"SQLite format 3\0" + secret.encode() + b"\0")
    blocked = redaction.redact_tree(tmp_path, known={secret})
    assert not blocked["clean"] and archived.exists()
    assert secret not in json.dumps(blocked)
