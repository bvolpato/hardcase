import hashlib
import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import yaml

from hc.store import EVENT_STREAM_GAP, MAX_CASE_BYTES, Store, cost_summary, iter_jsonl_records

CASE = """---
id: example
title: Example
timeout_seconds: 600
custom_metadata:
  description: kept
---

Build the real thing.
"""
PROFILE = {
    "id": "custom-model",
    "name": "Custom model",
    "harness": "codex",
    "model": "test-model",
    "effort": "high",
    "options": {"network": False},
}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(self.root)

    def case(self):
        return self.store.save_case("example", CASE)

    def test_case_network_hosts_are_validated_before_persistence(self):
        for hosts in (
            None,
            "huggingface.co",
            ["*.hf.co"],
            ["https://hf.co"],
            ["hf.co:443"],
            ["hf.co"] * 129,
        ):
            with self.subTest(hosts=hosts), self.assertRaises(ValueError):
                self.store.save_case(
                    "example",
                    CASE.replace(
                        "timeout_seconds: 600",
                        "timeout_seconds: 600\nnetwork_domains: " + json.dumps(hosts),
                    ),
                )
            self.assertFalse((self.root / "cases" / "example.md").exists())
        saved = self.store.save_case(
            "example",
            CASE.replace(
                "timeout_seconds: 600", "timeout_seconds: 600\nnetwork_domains: [huggingface.co]"
            ),
        )
        self.assertEqual(saved["network_domains"], ["huggingface.co"])

    def new_run(self):
        return self.store.new_run(self.case(), PROFILE)

    def test_default_data_directory_rejects_an_external_symlink(self):
        project = self.root / "project"
        project.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (project / ".hardcase").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "escapes"):
            Store(project)
        self.assertEqual(list(outside.iterdir()), [])

    def test_external_data_keeps_runtime_state_separate_from_project_configuration(self):
        project = self.root / "project"
        project.mkdir()
        data = self.root / "runtime-state"
        data.mkdir()
        selected = self.root / "selected-data"
        selected.symlink_to(data, target_is_directory=True)
        configuration = {"profiles": [PROFILE], "pricing": {"test-model": {"input_per_million": 2}}}
        (project / "profiles.yaml").write_text(json.dumps(configuration))
        (project / "suites.yaml").write_text("quick: [example]\n")
        store = Store(project, data_dir=selected)
        case = store.save_case("example", CASE)
        before = {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}
        run = store.new_run(case, store.profile(PROFILE["id"]))
        directory = store.run_dir(run["id"])
        self.assertEqual(store.data, data.resolve())
        self.assertEqual(store.runs_dir, data.resolve() / "runs")
        self.assertEqual(directory, data.resolve() / "runs" / run["id"])
        self.assertFalse(directory.is_relative_to(project))
        self.assertEqual(store.case("example"), case)
        self.assertEqual(store.profiles(), [PROFILE])
        self.assertEqual(store.pricing(), configuration["pricing"])
        self.assertEqual(store.suites(), {"quick": ["example"]})
        store.update_run(run["id"], status="completed", custom_result="retained")
        self.assertEqual(store.run(run["id"])["custom_result"], "retained")
        self.assertEqual([record["id"] for record in store.runs()], [run["id"]])
        (directory / "stdout.log").write_text("external stdout\n")
        (directory / "events.jsonl").write_text('{"type":"item.completed"}\n')
        self.assertIn("external stdout", store.read_log(run["id"]))
        self.assertEqual(store.read_events(run["id"]), [{"type": "item.completed"}])
        self.assertTrue((directory / ".write.lock").is_file())
        self.assertFalse((project / ".hardcase").exists())
        self.assertEqual(
            {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}, before
        )

    def test_shared_external_data_reopens_without_rewriting_runtime_records(self):
        project = self.root / "project-a"
        other_project = self.root / "project-b"
        project.mkdir()
        (other_project / "cases").mkdir(parents=True)
        (other_project / "cases/example.md").write_text(
            CASE.replace("title: Example", "title: Other")
        )
        data = self.root / "shared-state"
        store = Store(project, data_dir=data)
        run = store.new_run(store.save_case("example", CASE), PROFILE)
        original = store.update_run(
            run["id"],
            status="running",
            app={
                "status": "running",
                "pid": 424242,
                "pgid": 424242,
                "port": 48123,
                "owner_token": "historical-owner",
                "identities": [{"pid": 424242, "create_time": 123.5}],
            },
            provenance={"native_session_id": "saved-session", "process_pid": 434343},
            workspace="/historical/workspace",
        )
        directory = store.run_dir(run["id"])
        (directory / "events.jsonl").write_text(
            '{"type":"native-fixture","session_id":"saved-session"}\n'
        )

        def snapshot():
            return {
                path.relative_to(self.root): (
                    path.is_dir(),
                    path.stat().st_mtime_ns,
                    None if path.is_dir() else path.read_bytes(),
                )
                for path in self.root.rglob("*")
            }

        before = snapshot()
        reopened = Store(other_project, data_dir=data)
        self.assertEqual(snapshot(), before)
        self.assertEqual(reopened.run(run["id"]), original)
        self.assertEqual(reopened.run_dir(run["id"]), directory)
        self.assertEqual(reopened.case("example")["title"], "Other")
        self.assertEqual(reopened.run(run["id"])["case_snapshot"]["title"], "Example")
        self.assertEqual(snapshot(), before)
        self.assertFalse((project / ".hardcase").exists())
        self.assertFalse((other_project / ".hardcase").exists())

    def test_external_data_rejects_internal_escapes_and_invalid_run_ids(self):
        project = self.root / "project"
        project.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        protected = outside / "run.json"
        protected.write_text('{"id":"safe","marker":"unchanged"}')
        for escape in (
            "runs_at_open",
            "runs_after_open",
            "data_after_open",
            "run_directory",
            "run_record",
        ):
            with self.subTest(escape=escape):
                data = self.root / escape
                data.mkdir()
                if escape == "runs_at_open":
                    (data / "runs").symlink_to(outside, target_is_directory=True)
                    with self.assertRaisesRegex(ValueError, "escapes"):
                        Store(project, data_dir=data)
                    continue
                store = Store(project, data_dir=data)
                if escape in {"runs_after_open", "data_after_open"}:
                    if escape == "data_after_open":
                        data.rmdir()
                        data.symlink_to(outside, target_is_directory=True)
                    else:
                        (data / "runs").symlink_to(outside, target_is_directory=True)
                    with self.assertRaisesRegex(ValueError, "escapes"):
                        store.run_dir("safe")
                    with self.assertRaisesRegex(ValueError, "escapes"):
                        store.runs()
                    continue
                (data / "runs").mkdir()
                if escape == "run_directory":
                    (data / "runs/safe").symlink_to(outside, target_is_directory=True)
                    with self.assertRaisesRegex(ValueError, "escapes"):
                        store.run_dir("safe")
                    continue
                (data / "runs/safe").mkdir()
                (data / "runs/safe/run.json").symlink_to(protected)
                with self.assertRaisesRegex(ValueError, "escapes"):
                    store.run("safe")
                with self.assertRaisesRegex(ValueError, "escapes"):
                    store.save_run({"id": "safe", "marker": "changed"})
                with self.assertRaisesRegex(ValueError, "escapes"):
                    store.update_run("safe", marker="changed")
                self.assertEqual(json.loads(protected.read_text())["marker"], "unchanged")
        store = Store(project, data_dir=self.root / "valid-data")
        for invalid in ("../secret", "/tmp/run", "a/b", "a\\b", "..", "", "a" * 152):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    store.run_dir(invalid)
                with self.assertRaises(ValueError):
                    store.save_run({"id": invalid})

    def test_cross_instance_external_data_updates_preserve_all_fields(self):
        project = self.root / "project"
        project.mkdir()
        data = self.root / "shared-state"
        stores = [Store(project, data_dir=data) for _ in range(4)]
        run = stores[0].new_run(stores[0].save_case("example", CASE), PROFILE)
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = [
                executor.submit(
                    stores[index % len(stores)].update_run, run["id"], **{f"field_{index}": index}
                )
                for index in range(40)
            ]
            for future in futures:
                future.result()
        reopened = Store(project, data_dir=data)
        saved = reopened.run(run["id"])
        for index in range(40):
            self.assertEqual(saved[f"field_{index}"], index)
        self.assertEqual(saved["case_snapshot"], run["case_snapshot"])
        self.assertTrue((reopened.run_dir(run["id"]) / ".write.lock").is_file())
        self.assertFalse((project / ".hardcase").exists())

    def test_case_edit_changes_revision_and_preserves_metadata(self):
        original = self.case()
        changed = self.store.save_case("example", CASE.replace("real thing", "complete thing"))
        self.assertNotEqual(original["revision"], changed["revision"])
        self.assertEqual(
            changed["revision"], hashlib.sha256(changed["markdown"].encode()).hexdigest()
        )
        self.assertEqual(changed["custom_metadata"], {"description": "kept"})
        self.assertEqual(changed["prompt"], "Build the complete thing.")
        self.assertEqual(self.store.cases(), [changed])
        with self.assertRaisesRegex(ValueError, "ID cannot change"):
            self.store.save_case("example", CASE.replace("id: example", "id: different"))
        self.assertEqual(self.store.case("example"), changed)

    def test_reserved_metadata_cannot_override_computed_fields(self):
        markdown = CASE.replace(
            "title: Example", "title: Example\nmarkdown: forged\nprompt: forged\nrevision: forged"
        )
        saved = self.store.save_case("example", markdown)
        self.assertEqual(saved["markdown"], markdown)
        self.assertEqual(saved["prompt"], "Build the real thing.")
        self.assertEqual(saved["revision"], hashlib.sha256(markdown.encode()).hexdigest())

    def test_all_suite_discovers_new_cases_without_membership_edits(self):
        self.case()
        (self.root / "suites.yaml").write_text('all: "*"\nquick: [example]\n')
        self.assertEqual(self.store.suites(), {"all": ["example"], "quick": ["example"]})
        self.store.save_case("second", CASE.replace("id: example", "id: second"))
        self.assertEqual(self.store.suites()["all"], ["example", "second"])
        self.assertEqual(self.store.suites()["quick"], ["example"])

    def test_parallel_case_rejects_shared_data_and_artifact_access(self):
        parallel = CASE.replace("title: Example", "title: Example\nconcurrency: parallel")
        self.assertEqual(self.store.save_case("example", parallel)["concurrency"], "parallel")
        for extra in (
            "data_scope: internal",
            "tags: [internal-data]",
            "external_artifacts: [/tmp/result.html]",
            "concurrency: invalid",
        ):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.store.save_case(
                    "example",
                    parallel.replace("concurrency: parallel", "concurrency: parallel\n" + extra),
                )

    def test_invalid_ids_and_symlinks_cannot_escape_store(self):
        for invalid in (
            "../secret",
            "a/../b",
            "a/b",
            "..",
            ".",
            "/tmp/case",
            "a\\b",
            "",
            "a" * 152,
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.store.run_dir(invalid)
                with self.assertRaises(ValueError):
                    self.store.save_case(invalid, CASE)
        with tempfile.TemporaryDirectory() as outside:
            self.store.runs_dir.mkdir(parents=True)
            (self.store.runs_dir / "escaped").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "escapes"):
                self.store.run_dir("escaped")
            (self.root / "cases").mkdir()
            (self.root / "cases" / "example.md").symlink_to(Path(outside) / "secret.md")
            with self.assertRaisesRegex(ValueError, "escapes"):
                self.case()

    def test_malformed_frontmatter_and_invalid_timeout_leave_case_unchanged(self):
        original = self.case()
        invalid_cases = [
            "No frontmatter",
            "---\nid: example\n",
            "---\nid: [broken\n---\nTask",
            "---\n- list\n---\nTask",
            CASE.replace("600", "59"),
            CASE.replace("600", "86401"),
            CASE.replace("600", "true"),
            CASE.replace("600", "600.0"),
            CASE.replace("title: Example", "title: [bad]"),
            CASE.replace("title: Example", "tags: string"),
            CASE.replace("title: Example", "repository: {url: file:///etc/passwd}"),
            CASE.replace(
                "title: Example", "repository: {url: 'https://user:secret@example.com/repo'}"
            ),
            CASE.replace("title: Example", "launch: {command: 'echo shell'}"),
            CASE + "x" * MAX_CASE_BYTES,
        ]
        for markdown in invalid_cases:
            with self.subTest(markdown=markdown[:100]):
                with self.assertRaises(ValueError):
                    self.store.save_case("example", markdown)
                self.assertEqual(self.store.case("example"), original)

    def test_case_symlink_cannot_overwrite_other_store_configuration(self):
        (self.root / "cases").mkdir()
        configuration = self.root / "profiles.yaml"
        configuration.write_text("profiles: []\n")
        (self.root / "cases" / "example.md").symlink_to(configuration)
        with self.assertRaisesRegex(ValueError, "escapes"):
            self.case()
        self.assertEqual(configuration.read_text(), "profiles: []\n")

    def test_failed_atomic_replace_preserves_original(self):
        original = self.case()
        with patch("hc.store.os.replace", side_effect=OSError("disk failed")):
            with self.assertRaisesRegex(OSError, "disk failed"):
                self.store.save_case("example", CASE.replace("real thing", "changed thing"))
        self.assertEqual(self.store.case("example"), original)
        self.assertEqual(
            list((self.root / "cases").iterdir()), [self.root / "cases" / "example.md"]
        )

    def test_run_snapshots_stay_unchanged_after_case_edit(self):
        case = self.case()
        profile = dict(PROFILE, options={"network": False})
        run = self.store.new_run(case, profile)
        directory = self.store.run_dir(run["id"])
        self.assertEqual(run["status"], "queued")
        self.assertIsNone(run["usage"]["cost_usd"])
        self.assertEqual(run["validation"]["status"], "unverified")
        for subdirectory in ("workspace", "artifacts", "evidence"):
            self.assertTrue((directory / subdirectory).is_dir())
        self.assertEqual((directory / "case.md").read_text(), CASE)
        self.assertEqual((directory / "prompt.txt").read_text(), case["prompt"])
        self.store.save_case("example", CASE.replace("real thing", "new thing"))
        case["title"] = "Mutated caller"
        profile["options"]["network"] = True
        self.assertEqual(run["case_snapshot"]["title"], "Example")
        self.assertFalse(run["profile"]["options"]["network"])
        self.assertEqual(self.store.run(run["id"]), run)
        self.assertNotEqual(self.store.case("example")["revision"], run["case_revision"])

    def test_concurrent_updates_do_not_lose_unrelated_fields(self):
        run = self.new_run()
        with ThreadPoolExecutor(max_workers=12) as executor:
            futures = [
                executor.submit(self.store.update_run, run["id"], **{f"field_{index}": index})
                for index in range(50)
            ]
            for future in futures:
                future.result()
        saved = self.store.run(run["id"])
        for index in range(50):
            self.assertEqual(saved[f"field_{index}"], index)
        with self.assertRaisesRegex(ValueError, "ID cannot change"):
            self.store.update_run(run["id"], id="different")

    def test_runs_order_newest_first(self):
        self.assertEqual(self.store.runs(), [])
        first = self.new_run()
        second = self.new_run()
        self.assertEqual([run["id"] for run in self.store.runs()], [second["id"], first["id"]])
        self.store.save_run({"id": "old", "created_at": "2000-01-01T00:00:00Z"})
        self.assertEqual(self.store.runs()[-1]["id"], "old")

    def test_profiles_preserve_options_and_expose_explicit_pricing(self):
        config = {"profiles": [PROFILE], "pricing": {"test-model": {"input_per_million": 2}}}
        (self.root / "profiles.yaml").write_text(json.dumps(config))
        (self.root / "suites.yaml").write_text("quick: [example]\n")
        self.assertEqual(self.store.profiles(), [PROFILE])
        self.assertEqual(self.store.profile(PROFILE["id"]), PROFILE)
        self.assertEqual(self.store.pricing(), config["pricing"])
        self.assertEqual(self.store.suites(), {"quick": ["example"]})
        with self.assertRaises(KeyError):
            self.store.profile("missing")
        (self.root / "profiles.yaml").write_text("profiles: [unclosed")
        with self.assertRaisesRegex(ValueError, "Invalid YAML"):
            self.store.profiles()

    def test_pricing_updates_preserve_profiles_raw_usage_and_start_snapshot(self):
        original = {
            "input_per_million": 2,
            "output_per_million": 10,
            "cache_read_per_million": 0.2,
            "cache_write_per_million": 3,
            "source": "manual",
        }
        unrelated = {"input_per_million": 1, "output_per_million": 4}
        configuration = {
            "profiles": [PROFILE],
            "pricing": {"other/model": unrelated},
            "default_suite": "quick",
        }
        (self.root / "profiles.yaml").write_text(json.dumps(configuration))
        self.assertEqual(self.store.save_pricing(PROFILE["model"], original), original)
        run = self.new_run()
        usage = {
            "input_tokens": 100,
            "cached_input_tokens": 25,
            "output_tokens": 10,
            "cost_usd": 0.031,
            "cost_source": "reported",
        }
        self.store.update_run(run["id"], status="completed", usage=usage)
        record_path = self.store.run_dir(run["id"]) / "run.json"
        persisted = record_path.read_bytes()
        replacement = {**original, "input_per_million": 4, "notes": "Updated explicit rate"}
        saved = self.store.save_pricing(PROFILE["model"], replacement)
        saved["input_per_million"] = 999
        reopened = Store(self.root)
        self.assertEqual(reopened.pricing()[PROFILE["model"]], replacement)
        self.assertEqual(reopened.pricing()["other/model"], unrelated)
        self.assertEqual(reopened.profiles(), [PROFILE])
        configuration = yaml.safe_load((self.root / "profiles.yaml").read_text())
        self.assertEqual(configuration["default_suite"], "quick")
        self.assertEqual(record_path.read_bytes(), persisted)
        historical = reopened.run(run["id"])
        self.assertEqual(historical["usage"], usage)
        self.assertEqual(historical["pricing_at_start"], original)
        next_run = reopened.new_run(reopened.case("example"), PROFILE)
        self.assertEqual(next_run["pricing_at_start"], replacement)

    def test_pricing_atomic_write_failure_preserves_existing_configuration(self):
        original = {"input_per_million": 2, "output_per_million": 10}
        self.store.save_pricing("vendor/model", original)
        path = self.root / "profiles.yaml"
        persisted = path.read_bytes()
        with patch("hc.store.os.replace", side_effect=OSError("pricing disk failed")):
            with self.assertRaisesRegex(OSError, "pricing disk failed"):
                self.store.save_pricing("vendor/model", {**original, "input_per_million": 8})
        self.assertEqual(path.read_bytes(), persisted)
        self.assertEqual(self.store.pricing(), {"vendor/model": original})

    def test_invalid_pricing_identifier_or_shape_does_not_mutate_file(self):
        self.store.save_pricing("valid", {"input_per_million": 2, "output_per_million": 10})
        path = self.root / "profiles.yaml"
        persisted = path.read_bytes()
        invalid = [
            ("", {}),
            ("   ", {}),
            ("a" * 201, {}),
            ("model\nname", {}),
            ("valid", None),
            ("valid", []),
            ("valid", {"input_per_million": float("nan")}),
        ]
        for model, record in invalid:
            with self.subTest(model=model, record=record):
                with self.assertRaises(ValueError):
                    self.store.save_pricing(model, record)
                self.assertEqual(path.read_bytes(), persisted)

    def test_tolerant_events_and_log_tails_are_bounded(self):
        run = self.new_run()
        directory = self.store.run_dir(run["id"])
        (directory / "events.jsonl").write_bytes(
            b'{"type":"start"}\nplain output\n[]\n\xff\n{"type":"done"}\n{"partial":'
        )
        events = self.store.read_events(run["id"])
        self.assertEqual(events[:2], [{"type": "start"}, {"type": "done"}])
        self.assertEqual(events[2]["type"], EVENT_STREAM_GAP)
        self.assertEqual(events[2]["reason"], "invalid_json_record")
        self.assertIn("events.jsonl", self.store.read_log(run["id"]))
        (directory / "stdout.log").write_text("excluded-prefix" + "x" * 100_000 + "stdout-tail")
        (directory / "stderr.log").write_text("excluded-prefix" + "e" * 100_000 + "stderr-tail")
        log = self.store.read_log(run["id"], limit=100)
        self.assertIn("stdout-tail", log)
        self.assertIn("stderr-tail", log)
        self.assertNotIn("excluded-prefix", log)
        self.assertLess(len(log), 140)
        self.assertEqual(self.store.read_log(run["id"], limit=0), "")
        with patch("hc.store.MAX_EVENTS_BYTES", 18):
            self.assertEqual(self.store.read_events(run["id"]), events)

    def test_oversized_record_is_drained_without_losing_later_terminal(self):
        from hc.telemetry import parse_events

        records = [
            {"type": "tool_use", "payload": "x" * 2000},
            {
                "type": "result",
                "subtype": "success",
                "model": "test-model",
                "usage": {"input_tokens": 50, "output_tokens": 10},
            },
        ]
        payload = "".join(json.dumps(event) + "\n" for event in records).encode()

        class BoundedReader(io.BytesIO):
            def readline(self, size=-1):
                if not 0 < size <= 513:
                    raise AssertionError("Reader requested an unbounded record allocation")
                return super().readline(size)

        with patch("hc.store.MAX_EVENT_RECORD_BYTES", 512):
            events = list(iter_jsonl_records(BoundedReader(payload), source="test"))
        self.assertEqual(events[0]["type"], EVENT_STREAM_GAP)
        self.assertEqual(events[0]["reason"], "record_too_large")
        parsed = parse_events("custom", events, "test-model")
        self.assertTrue(parsed["completed"])
        self.assertIsNone(parsed["error"])
        self.assertFalse(parsed["event_stream"]["complete"])
        self.assertEqual(parsed["usage"]["coverage"], "partial")
        self.assertEqual(parsed["usage"]["input_tokens"], 50)

    def test_event_scan_is_bounded_to_the_file_snapshot_not_future_appends(self):
        first = b'{"type":"first"}\n'
        later = b'{"type":"later"}\n'
        records = list(
            iter_jsonl_records(io.BytesIO(first + later), source="test", byte_limit=len(first))
        )
        self.assertEqual(records, [{"type": "first"}])
        records = list(
            iter_jsonl_records(io.BytesIO(first), source="test", byte_limit=len(first) + 10)
        )
        self.assertEqual(records[-1]["type"], EVENT_STREAM_GAP)
        self.assertEqual(records[-1]["reason"], "file_changed_during_read")


class CostSummaryTests(unittest.TestCase):
    def run_record(self, cost, **changes):
        run = {
            "case_id": "example",
            "case_title": "Example",
            "model": "m1",
            "harness": "codex",
            "effort": "high",
            "status": "completed",
            "usage": {
                "cost_usd": cost,
                "input_tokens": 100,
                "cached_input_tokens": 80,
                "output_tokens": 10,
            },
        }
        run.update(changes)
        return run

    def test_zero_cost_is_measured_unknown_is_not_zero_and_cached_is_not_added(self):
        runs = [
            self.run_record(None),
            self.run_record(0),
            self.run_record(1.25),
            self.run_record(None, status="queued"),
        ]
        summary = cost_summary(runs)
        self.assertEqual(summary["total_runs"], 4)
        self.assertEqual(summary["measured_runs"], 2)
        self.assertEqual(summary["unknown_runs"], 2)
        self.assertEqual(summary["known_usd"], 1.25)
        self.assertEqual(summary["input_tokens"], 400)
        self.assertEqual(summary["output_tokens"], 40)
        self.assertEqual(summary["by_model"][0]["input_tokens"], 400)
        self.assertEqual(summary["by_case"][0]["unknown_runs"], 2)

    def test_nonfinite_invalid_and_missing_costs_remain_unknown(self):
        runs = [
            self.run_record(value) for value in (float("nan"), float("inf"), -1, True, "0", 10**400)
        ]
        runs.append(self.run_record(None, usage=None))
        summary = cost_summary(runs)
        self.assertEqual(summary["unknown_runs"], 7)
        self.assertEqual(summary["measured_runs"], 0)
        self.assertEqual(summary["known_usd"], 0)

    def test_grouping_preserves_harness_effort_and_case(self):
        runs = [
            self.run_record(1),
            self.run_record(2, effort="xhigh"),
            self.run_record(3, harness="claude", case_id="another", case_title="Another"),
            self.run_record(4, model="m2"),
        ]
        summary = cost_summary(runs)
        self.assertEqual(summary["known_usd"], 10)
        self.assertEqual(len(summary["by_model"]), 4)
        self.assertEqual(len(summary["by_case"]), 2)
        cases = {row["case_id"]: row for row in summary["by_case"]}
        self.assertEqual(cases["example"]["known_usd"], 7)
        self.assertEqual(cases["another"]["case_title"], "Another")

    def test_profile_fallback_does_not_invent_prices(self):
        summary = cost_summary(
            [{"case_id": "example", "profile_id": PROFILE["id"], "usage": {"input_tokens": 500}}],
            [PROFILE],
        )
        self.assertEqual(summary["by_model"][0]["model"], PROFILE["model"])
        self.assertEqual(summary["by_model"][0]["effort"], PROFILE["effort"])
        self.assertEqual(summary["unknown_runs"], 1)


    def test_dropin_cases_and_plain_prompts_merge_without_modifying_repo(self):
        with tempfile.TemporaryDirectory() as root_str:
            root = Path(root_str)
            repo = root / "repo"
            data = root / "user-home-hardcase"
            extra = root / "portable-prompts"
            (repo / "cases").mkdir(parents=True)
            (repo / "cases" / "01-base.md").write_text(
                CASE.replace("id: example", "id: 01-base").replace("title: Example", "title: Base")
            )
            (data / "cases").mkdir(parents=True)
            (data / "cases" / "02-plain-dropin.md").write_text(
                "# Build a solar system\n\nDeliver solar.html with animated orbits.\n"
            )
            extra.mkdir()
            (extra / "01-base.md").write_text(
                CASE.replace("id: example", "id: 01-base").replace(
                    "title: Example", "title: Override"
                )
            )
            (extra / "03-note.txt").write_text("Create hello.svg with a clean mountain scene.\n")
            store = Store(repo, data_dir=data, cases_dirs=[extra])
            cases = {case["id"]: case for case in store.cases()}
            self.assertEqual(sorted(cases), ["01-base", "02-plain-dropin", "03-note"])
            self.assertEqual(cases["01-base"]["title"], "Override")
            self.assertEqual(cases["02-plain-dropin"]["title"], "02 Plain Dropin")
            self.assertIn("animated orbits", cases["02-plain-dropin"]["prompt"])
            self.assertTrue(cases["02-plain-dropin"]["markdown"].startswith("---\n"))
            self.assertEqual(
                cases["03-note"]["prompt"], "Create hello.svg with a clean mountain scene."
            )

    def test_user_profiles_overlay_extends_repo_profiles(self):
        with tempfile.TemporaryDirectory() as root_str:
            root = Path(root_str)
            repo = root / "repo"
            data = root / "user-home-hardcase"
            repo.mkdir()
            data.mkdir()
            (repo / "profiles.yaml").write_text(
                "profiles:\n  - {id: base, harness: grok, model: grok-4.7, effort: high}\n"
                "pricing:\n  grok-4.7:\n    input_per_million: 2.0\n    output_per_million: 6.0\n"
            )
            (data / "profiles.yaml").write_text(
                "profiles:\n  - {id: local, harness: grok, model: grok-4.7, effort: xhigh}\n"
                "pricing:\n  grok-4.7:\n    input_per_million: 1.5\n    output_per_million: 5.0\n"
            )
            store = Store(repo, data_dir=data)
            self.assertEqual([p["id"] for p in store.profiles()], ["base", "local"])
            self.assertEqual(store.pricing()["grok-4.7"]["input_per_million"], 1.5)


if __name__ == "__main__":
    unittest.main()
