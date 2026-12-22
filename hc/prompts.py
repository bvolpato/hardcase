"""The prompt a harness receives: the case text plus the Hardcase execution contract.

The case Markdown is never edited. Shared literal paths are namespaced per run, and the
contract states where to write, which browser to use, and what must not be called.
"""

from __future__ import annotations

import json
from pathlib import Path

from .browser import cdp_url
from .host_tools import validate_tools


def effective_prompt(
    case: dict, profile: dict, workspace: Path, browser_url: str | None = None
) -> tuple[str, dict]:
    """Keep source Markdown intact, but namespace literal shared output paths."""
    browser_url = browser_url or cdp_url()
    model, effort = profile["model"], profile["effort"]
    body = case["prompt"]
    paths = {}
    for source in case.get("external_artifacts", []):
        if isinstance(source, str) and source.startswith("/tmp/"):
            paths[source] = str(workspace / Path(source).name)
    for source in case.get("cache_paths", []):
        if isinstance(source, str) and source.startswith("/tmp/"):
            paths[source] = str(workspace / "tmp" / Path(source.rstrip("/")).name) + (
                "/" if source.endswith("/") else ""
            )
    for source, target in sorted(paths.items(), key=lambda item: -len(item[0])):
        body = body.replace(source, target)
    policy = f"""

## Hardcase execution contract

Hardcase selected {model} at reasoning effort {effort} for this run. If you use
subagents or subexecutors, prefer the same model and effort. Do not call other
generative models through APIs, CLIs, tools, plugins, image generators, or
summarizers. Local non-generative embeddings and speech models explicitly
required by the case are allowed.

The working directory is {workspace}. Produce the actual requested work here.
Do not read other Hardcase runs, other models' outputs, or modify the Hardcase
platform, its run metadata, or unrelated user files. This is an independent run.
No commits, pushes, deployments, Slack writes, or production mutations are
authorized. Preserve existing files outside this workspace. Use uv and pnpm.
Task-relevant dependency installation and documented cache use are allowed.
Use normal sandbox approval when needed; never disable or bypass permissions.
Use apply_patch for source edits when available. Validation is required.
Do not generate task-state, checkpoint, or handoff prose files.

For browser validation, attach Playwright to the browser Hardcase provides with
chromium.connectOverCDP("{browser_url}") (Python: connect_over_cdp).
Use this endpoint for this run even if other instructions name a different browser.
Never launch a browser. Create an isolated context for this local deliverable,
close that context when finished, then disconnect the CDP connection with
browser.close(). Never close existing contexts or the browser process.

This run is non-interactive and ends when you send your final response. Nothing
wakes you up later: background tasks and detached processes are stopped at that
point. Run long builds, renders, and tests in the foreground and wait for them to
finish before your final response.

Literal /tmp output paths in the source prompt are namespaced to this workspace
for archival and to avoid overwriting another run. The original case is saved
unchanged alongside the effective prompt. Model caches belong in ./tmp/.
If a repository was specified, it is ALREADY checked out in this directory.
Historical git-clone/cd/claude snippets describe the source context, not commands
to start another harness. Work in the prepared checkout.

Before your final response, keep one final working version of each deliverable.
Put intermediate renders, temporary QA snapshots, duplicate working copies, and
superseded screenshots in ./tmp/. Keep a small set of representative final
captures and any additional evidence needed to prove distinct required behaviors.
Remove obsolete generated outputs after you verify their replacements. Preserve
the final sources, local assets, manifests, lockfiles, reproduction scripts, and
evidence needed to run or verify the result. Never remove a required runtime asset
or the only proof of a behavior. Hardcase archives the result and removes scratch
files and dependency installations after this run finishes.

### App launch manifest

Plain static HTML and its local assets need no hardcase-app.json: Hardcase can
preview and capture the archived HTML directly. Do not add a server just for that.
If your deliverable needs a server, or is a runnable terminal app, write ONE valid
JSON object to hardcase-app.json at the WORKSPACE ROOT. Pick and adapt an example
below to the files and CLI flags you actually implemented; do not copy a nonexistent
app.py or create all three examples.

Python web app (app.py must implement these --host and --port arguments):
```json
{{
  "command": ["uv", "run", "app.py", "--host", "127.0.0.1", "--port", "{{port}}"],
  "cwd": ".",
  "kind": "web",
  "port": 0
}}
```

Vite web app (Vite and the project's dependencies must already be installed):
```json
{{
  "command": ["pnpm", "exec", "vite", "--host", "127.0.0.1", "--port", "{{port}}", "--strictPort"],
  "cwd": ".",
  "kind": "web",
  "port": 0
}}
```

Terminal app (substitute the actual script filename):
```json
{{
  "command": ["uv", "run", "02_lamp.py"],
  "cwd": ".",
  "kind": "terminal"
}}
```

- command is an argv ARRAY, not a shell command. There is no shell expansion of
  $PORT, ~, &&, pipes, or background &. Run one foreground process; use a launcher
  script if coordination is needed. Do setup/build work before handing over.
- cwd is relative to this workspace and must exist. Use "." for its root, or
  e.g. "web" for a project in ./web; the manifest itself still belongs at the root.
- kind is only "web" or "terminal". There is no "static" kind.
- For web apps, port: 0 asks Hardcase to choose a free port. Use literal "{{port}}"
  for a port argument; Hardcase replaces it and sets PORT and HARDCASE_PORT.
  Apps may instead read their port from those environment variables.
  Bind to 127.0.0.1, never 0.0.0.0, and do not silently switch to another port.
- The root URL / must render the application or redirect to its actual UI route.
  Hardcase opens http://127.0.0.1:<allocated-port>/; it does not read
  manifest fields such as entry, url, env, or host. Supported optional port_env
  names an alternate port environment variable; omit it unless needed.
- Terminal apps do not use port substitution. Start displays their manual command;
  Capture runs a short PTY session, not a browser or live interactive terminal.

Verify your chosen launch command yourself with an available test port, confirm
opening / reaches the web app, then stop your test server. Hardcase manages later starts
and stops. Do not leave detached servers or tmux sessions running. Never assume
an example port is unused. Include all assets locally where feasible.

Report validation honestly. Do not claim tests you did not run. Clearly label
incomplete features, access failures, synthetic data, and unverified behavior.
Never fabricate screenshots, benchmark measurements, production data, or costs.
"""
    if case.get("host_tools"):
        specs = validate_tools(case["host_tools"])
        defaults = "; ".join(
            f"{key}={value.replace('{workspace}', str(workspace))}"
            for spec in specs
            for key, value in spec["env"].items()
        )
        policy += (
            f"\nHost tools: {', '.join(spec['name'] for spec in specs)}. The sandbox cannot run "
            "these, so Hardcase forwards each call to the host. Run each call as its own command "
            "that starts with the tool name, with no leading VAR=value assignment, export, pipe, "
            "or chained command; other forms need an approval this session cannot give. Calls "
            "start in the current directory inside this workspace, and output and exit codes "
            "come back as usual. "
            + (f"Hardcase already sets {defaults}. " if defaults else "")
            + "Keep inputs and outputs inside this workspace. Every call is logged.\n"
        )
    if case.get("execution_context"):
        policy += "\nRepository context: " + str(case["execution_context"]) + "\n"
    if case.get("safety"):
        policy += (
            "\nCase safety constraints (mandatory):\n" + json.dumps(case["safety"], indent=2) + "\n"
        )
        policy += (
            "Respect every safety constraint declared above. Use bounded read-only queries, "
            "avoid unbounded scans or external data exports, and report blockers honestly "
            "instead of fabricating data.\n"
        )
    return body.rstrip() + policy, paths
