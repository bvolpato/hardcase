# Hardcase

A local catalog and runner for hard, artifact-producing prompts. Compare a harness, exact model, and reasoning effort across versioned cases. Keep the original prompt, execution transcript, generated files, browser evidence, and reported usage together. No database.

All run archives, logs, browser state, and optional custom cases stay locally under `~/.hardcase` by default (never committed to Git).

## Quick start

Requirements: `uv`, Playwright Chromium (or `HARDCASE_BROWSER_PATH`), and whichever authenticated harness CLIs you want to evaluate (`grok`, `claude`, `codex`, `agy`, `cursor-agent`, `opencode`, or a custom command).

```sh
uv sync --locked --group dev
uv run --locked playwright install chromium
uv run --locked python hardcase.py doctor
uv run --locked python hardcase.py serve
```

Open http://127.0.0.1:8420. The read-only artifact origin uses port 8421.

For long campaigns, run the durable worker and UI separately:

```sh
uv run --locked python hardcase.py worker --workers 4
uv run --locked python hardcase.py serve --external-worker
```

## Local state at `~/.hardcase`

By default, Hardcase stores all runtime state locally under `~/.hardcase/`:

- `~/.hardcase/runs/<run-id>/`: original case snapshot, effective prompt, invocation metadata, raw `events.jsonl`, `run.json`, generated `workspace/`, `artifacts/`, and `evidence/`.
- `~/.hardcase/cases/`: optional drop-in prompt folder (see below).
- `~/.hardcase/profiles.yaml` and `~/.hardcase/suites.yaml`: optional local overlays merged on top of the repository's `profiles.yaml` and `suites.yaml`.
- `~/.hardcase/logs/` and `~/.hardcase/browser/`: managed headless Chrome supervisor logs and isolated profile.

Override the state directory with `--data-dir PATH` or `HARDCASE_DATA_DIR=/path/to/state`.

## Drop-in prompts folder (portable across machines)

To run your own prompts on any machine without editing the repository, drop `.md` or `.txt` files into `~/.hardcase/cases/` or pass one or more `--cases-dir` folders (or `HARDCASE_CASES_DIR`):

```sh
mkdir -p ~/.hardcase/cases
cp /path/to/my-prompt.md ~/.hardcase/cases/
uv run --locked python hardcase.py doctor

# Or point directly at any folder of prompts:
uv run --locked python hardcase.py --cases-dir ~/my-prompts serve
```

Drop-in files can either:

1. Include Hardcase YAML frontmatter (`id`, `title`, `summary`, `suite`, `tags`, `timeout_seconds`, `artifact_patterns`, `hero_images`, etc.), or
2. Be plain Markdown/text prompts without frontmatter. Hardcase automatically assigns sensible defaults (`id` from filename, `suite: custom`, `concurrency: parallel`, 1-hour budget, all generated files archived, automatic browser screenshots) and snapshots valid frontmatter into each run.

Case directories are merged in order: `cases/` < `~/.hardcase/cases/` < `--cases-dir` (later folders override earlier ones by case ID).

## Supported harnesses

Check installed harnesses without calling any model:

```sh
uv run --locked python hardcase.py doctor
```

| Harness | CLI | Efforts | Notes |
|---|---|---|---|
| `grok` | `grok` | `low`, `medium`, `high`, `xhigh` | Headless `stream-json` mode with `--sandbox enabled`, `--permission-mode auto`, `--no-memory`, `--no-plan`, `--no-subagents`. |
| `claude` | `claude` | `low`, `medium`, `high`, `xhigh`, `max` | Exact model and effort with helper-model environment pins and Claude sandbox enabled. |
| `codex` | `codex` | `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra` | Workspace-write sandbox with exact host allowlist and automatic approval review. |
| `agy` | `agy` | `low`, `medium`, `high`, `max` | Stream-JSON print mode with sandbox enabled (or optional Vertex AI bridge via `options.vertex_project`). |
| `cursor-agent` | `cursor-agent` | `low`, `medium`, `high`, `xhigh`, `max` | Effort via `[effort=...]` override with sandbox and auto-review enabled. |
| `opencode` | `opencode` | `low`, `high`, `max` | Per-run loopback OpenAI-compatible gateway and outer OS sandbox. |
| `custom` | Explicit argv | All | Wrapper receives `HC_MODEL`, `HC_EFFORT`, `HC_WORKSPACE`, `HC_RUN_DIR`. |

## Running evaluations

Keep `serve` (or `worker` + `serve --external-worker`) running, then submit runs:

```sh
# Run the quick suite (Pelican and Lamp) with Grok 4.7
uv run --locked python hardcase.py run --profile grok-4.7-high --suite quick --wait

# Run specific cases with Grok 4.7 at xhigh
uv run --locked python hardcase.py run --profile grok-4.7-xhigh \
  --case 01-pelican --case 14-homepage --wait

# Run an ad-hoc harness/model/effort selection without adding a profile
uv run --locked python hardcase.py run --harness grok \
  --model grok-4.7 --effort high --case 01-pelican --wait

# Check run status and estimated costs
uv run --locked python hardcase.py status
uv run --locked python hardcase.py status --json
```

Filter cases with repeatable `--tag` and `--exclude-tag` options:

```sh
uv run --locked python hardcase.py run --profile grok-4.7-high \
  --tag toy --exclude-tag internal-data --wait
```

## Browser, capture, and comparison

- Both `serve` and `worker` start a managed headless Chromium on `http://127.0.0.1:9334` with `--mute-audio` and an isolated profile under `~/.hardcase/browser/profile`. Override with `HARDCASE_BROWSER_CDP_URL` or `HARDCASE_BROWSER_PATH`.
- Use the web UI **Compare** tab to compare models across cases, inspect individual attempts side by side, or render side-by-side comparison videos (requires `ffmpeg`).
- `hardcase.py capture RUN_ID`, `start-app RUN_ID`, `stop-app RUN_ID`, `reconcile`, `prune-runs`, `prepare`, and `maintain` manage evidence, local apps, validation, and disk cleanup.

## Portable bundles

`results/` is git-ignored so run outputs stay local by default. When you explicitly want to share or move a reviewed snapshot to another machine, use the redaction-checked bundle commands (requires `gitleaks` for export):

```sh
uv run --locked python hardcase.py export-results /path/to/bundle
uv run --locked python hardcase.py scan-results /path/to/bundle
uv run --locked python hardcase.py hydrate-results /path/to/bundle
```

## Development and tests

```sh
uv run --locked pytest
uv run --locked ruff check .
cd web && pnpm test && pnpm build
```
