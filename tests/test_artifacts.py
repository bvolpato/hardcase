from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from hc.artifacts import (
    load_app_manifest,
    snapshot_artifacts,
    snapshot_external,
    validate_artifacts,
)


def png(pixel=b"\xff\x00\x00\xff"):
    def chunk(kind, content):
        return (
            struct.pack(">I", len(content))
            + kind
            + content
            + struct.pack(">I", zlib.crc32(kind + content) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00" + pixel))
        + chunk(b"IEND", b"")
    )


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="hardcase-artifacts-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.run = self.base / "run with spaces"
        self.workspace = self.run / "workspace"
        self.workspace.mkdir(parents=True)

    def write(self, relative, content, mode=0o644):
        path = self.workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        path.chmod(mode)
        return path

    def manifest(self, value):
        self.write("hardcase-app.json", json.dumps(value))

    def test_book_cover_cannot_substitute_for_required_pdf(self):
        case = {"id": "21-firecracker-field-guide", "artifact_patterns": ["book.pdf", "cover.png"]}
        self.write("cover.png", png())
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["checks"][0]["status"], "missing")
        self.write("book.pdf", "<html>Not a PDF</html>")
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(result["checks"][0]["status"], "failed")
        self.assertIn("PDF header", result["checks"][0]["detail"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_pelican3d_video_needs_h264_duration_rate_size_and_a_matching_still(self):
        def render(output, source, *encoding):
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    source,
                    *encoding,
                    str(self.workspace / output),
                ],
                check=True,
            )

        def validate():
            shutil.rmtree(self.run / "artifacts", ignore_errors=True)
            result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
            return result, {check["name"]: check for check in result["checks"]}

        h264 = ("-c:v", "libx264", "-pix_fmt", "yuv420p")
        case = {"id": "18-pelican3d", "artifact_patterns": ["18_pelican3d.mp4", "18_pelican3d.png"]}
        render("18_pelican3d.mp4", "color=c=gray:s=1280x720:d=8:r=24", *h264)
        render("18_pelican3d.png", "color=c=gray:s=1280x720", "-frames:v", "1")
        result, checks = validate()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(list(checks), ["video_probe", "png_decode", "still_resolution"])

        self.write("18_pelican3d.png", png())
        result, checks = validate()
        self.assertEqual(checks["still_resolution"]["status"], "failed")
        self.assertIn("1x1", checks["still_resolution"]["detail"])

        render("18_pelican3d.mp4", "color=c=gray:s=1280x720:d=2:r=12", *h264)
        result, checks = validate()
        self.assertEqual(checks["video_probe"]["status"], "failed")
        self.assertIn("expected at least 8s", checks["video_probe"]["detail"])
        self.assertIn("expected at least 24", checks["video_probe"]["detail"])

    def test_wasm_is_a_binary_file_with_explicit_mime_and_preserved_bytes(self):
        module = b"\x00asm\x01\x00\x00\x00"
        self.write("lm_lab.wasm", module)
        self.write("app.js", "console.log('ready');")
        # The binary MIME contract must not depend on the host's MIME registry.
        with patch("hc.artifacts.mimetypes.guess_type", return_value=(None, None)):
            items = snapshot_artifacts(self.run, {"artifact_patterns": ["lm_lab.wasm", "app.js"]})
        indexed = {item["name"]: item for item in items}
        wasm = indexed["lm_lab.wasm"]
        self.assertEqual((wasm["kind"], wasm["mime"]), ("file", "application/wasm"))
        self.assertEqual((self.run / "artifacts" / wasm["path"]).read_bytes(), module)
        self.assertEqual(wasm["size"], len(module))
        self.assertEqual(wasm["sha256"], hashlib.sha256(module).hexdigest())
        self.assertEqual(
            (indexed["app.js"]["kind"], indexed["app.js"]["mime"]), ("code", "text/plain")
        )

    def test_selection_preserves_html_dependency_tree_and_hashes(self):
        self.write(
            "report/index.html",
            '<html><head><link href="styles/main.css"></head><body><script src="app.js"></script><img src="../image.png"></body></html>',
        )
        self.write("report/styles/main.css", 'body { background: url("../../texture.png"); }')
        self.write("report/app.js", 'import {x} from "./helper.js";')
        self.write("report/helper.js", "export const x = 1;")
        self.write("image.png", png())
        self.write("texture.png", png(b"\x00\x00\x00\xff"))
        self.write("unrelated.py", "print('original source')")
        items = snapshot_artifacts(self.run, {"artifact_patterns": ["report/index.html"]})
        self.assertEqual(
            {item["path"] for item in items},
            {
                "workspace/report/index.html",
                "workspace/report/styles/main.css",
                "workspace/report/app.js",
                "workspace/report/helper.js",
                "workspace/image.png",
                "workspace/texture.png",
            },
        )
        for item in items:
            actual = (self.run / "artifacts" / item["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(actual).hexdigest(), item["sha256"])
            self.assertEqual(len(actual), item["size"])
            self.assertTrue(item["url"].startswith("/artifacts/run%20with%20spaces/workspace/"))

    def test_inline_css_dependencies_are_archived_with_the_page(self):
        self.write(
            "report/index.html",
            '<style>@import "theme file.css"; body { background: url("background image.png"); }</style>'
            '<div style="background-image: url(icon.png)"></div>',
        )
        self.write("report/theme file.css", "body { color: black; }")
        self.write("report/background image.png", png())
        self.write("report/icon.png", png())
        items = snapshot_artifacts(self.run, {"artifact_patterns": ["report/index.html"]})
        self.assertEqual(
            {item["path"] for item in items},
            {
                "workspace/report/index.html",
                "workspace/report/theme file.css",
                "workspace/report/background image.png",
                "workspace/report/icon.png",
            },
        )

    def test_missing_inline_css_asset_does_not_change_content_validation(self):
        self.write(
            "index.html",
            '<html><body style="background: url(missing.png)">Report</body></html>',
        )
        case = {"artifact_patterns": ["index.html"]}
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(result["status"], "passed")

    def test_only_referenced_vendor_dependencies_are_captured_without_walking_vendor(self):
        files = {
            "index.html": b'<script src="vendor/three.js"></script><link href="vendor/style.css">',
            "vendor/three.js": b'import {x} from "./helper.js";',
            "vendor/helper.js": b"export const x = 1;",
            "vendor/style.css": b'body { background: url("./texture.png"); }',
            "vendor/texture.png": png(),
        }
        for name, data in files.items():
            self.write(name, data)
        self.write("vendor/unreferenced.js", "not a selected dependency")
        self.write("vendor/secrets/token.json", '{"token":"private"}')
        large = self.write("vendor/unreferenced-large.js", b"")
        with large.open("wb") as handle:
            handle.truncate(32 * 1024 * 1024 + 1)
        original_scandir = os.scandir

        def no_vendor_walk(path):
            if not isinstance(path, int) and Path(path).name.lower() == "vendor":
                raise AssertionError("Vendor must not be enumerated")
            return original_scandir(path)

        case = {"artifact_patterns": ["**/*"]}
        with patch("hc.artifacts.os.scandir", side_effect=no_vendor_walk):
            items = snapshot_artifacts(self.run, case)
            self.assertEqual({item["path"] for item in items}, {f"workspace/{p}" for p in files})
            # Repeated capture must rediscover the closure from archived HTML alone.
            self.workspace.rename(self.run / "retired-workspace")
            repeated = snapshot_artifacts(self.run, case)
        self.assertEqual({item["path"] for item in repeated}, {item["path"] for item in items})
        for item in items + repeated:
            data = files[item["path"].removeprefix("workspace/")]
            self.assertEqual((self.run / "artifacts" / item["path"]).read_bytes(), data)
            self.assertEqual(item["size"], len(data))
            self.assertEqual(item["sha256"], hashlib.sha256(data).hexdigest())

    def test_explicit_vendor_references_keep_secret_traversal_and_symlink_exclusions(self):
        forbidden = (
            "vendor/secrets/token.js",
            "vendor/credentials.json",
            "vendor/.env",
            "vendor/.private/config.js",
            "vendor/private.pem",
            "vendor/package-lock.json",
            "vendor/node_modules/package/main.js",
            "vendor/uv-cache/module.js",
        )
        for name in forbidden:
            self.write(name, "private content")
        self.write("vendor/private-key.js", "-----BEGIN RSA PRIVATE KEY-----\nprivate")
        self.write("vendor/three.js", "public code")
        outside = self.base / "outside.js"
        outside.write_text("outside content")
        (self.workspace / "vendor/linked-file.js").symlink_to(outside)
        (self.workspace / "vendor/linked-dir").symlink_to(self.base, target_is_directory=True)
        references = [
            "vendor/three.js",
            *forbidden,
            "vendor/private-key.js",
            "vendor/linked-file.js",
            "vendor/linked-dir/outside.js",
            "vendor/../../outside.js",
            "vendor/%2e%2e/%2e%2e/outside.js",
            "vendor/%2eenv",
        ]
        self.write("index.html", "".join(f'<script src="{name}"></script>' for name in references))
        items = snapshot_artifacts(self.run, {"artifact_patterns": ["index.html"]})
        self.assertEqual(
            {item["path"] for item in items},
            {"workspace/index.html", "workspace/vendor/three.js"},
        )

    def test_vendor_dependencies_share_size_and_entry_limits_after_selected_outputs(self):
        self.write(
            "index.html",
            '<script src="vendor/large.js"></script><script src="vendor/three.js"></script>'
            '<script src="vendor/three.js"></script>',
        )
        self.write("other.html", "another selected output")
        self.write("vendor/three.js", 'import "./helper.js";')
        self.write("vendor/helper.js", "public helper")
        large = self.write("vendor/large.js", b"")
        with large.open("wb") as handle:
            handle.truncate(32 * 1024 * 1024 + 1)
        case = {"artifact_patterns": ["*.html"]}
        with patch("hc.artifacts.MAX_ARTIFACTS", 3):
            items = snapshot_artifacts(self.run, case)
        self.assertEqual(
            {item["path"] for item in items},
            {"workspace/index.html", "workspace/other.html", "workspace/vendor/three.js"},
        )
        self.assertFalse((self.run / "artifacts/workspace/vendor/large.js").exists())
        with patch("hc.artifacts.MAX_ARTIFACTS", 4):
            repeated = snapshot_artifacts(self.run, case)
        self.assertEqual(
            {item["path"] for item in repeated},
            {item["path"] for item in items} | {"workspace/vendor/helper.js"},
        )

    def test_secret_vendor_lock_and_original_source_exclusion(self):
        for path in (
            ".env",
            "secrets/output.html",
            "node_modules/vendor.html",
            ".git/data.html",
            "package-lock.json",
            "private.pem",
        ):
            self.write(path, "not public")
        self.write(
            "hidden-key.txt",
            "-----BEGIN RSA PRIVATE KEY-----\nsecret\n-----END RSA PRIVATE KEY-----",
        )
        self.write("output.html", "<html><body>result</body></html>")
        self.write("source.py", "print('repository original')")
        items = snapshot_artifacts(
            self.run,
            {
                "artifact_patterns": [
                    "**/*.html",
                    "*.txt",
                    "*.pem",
                    ".env",
                    "package-lock.json",
                ]
            },
        )
        self.assertEqual([item["name"] for item in items], ["output.html"])

    def test_file_and_parent_symlinks_cannot_leak_outside_workspace(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.html").write_text("host secret")
        (self.workspace / "escape.html").symlink_to(outside / "secret.html")
        (self.workspace / "escape-dir").symlink_to(outside, target_is_directory=True)
        self.write(
            "index.html",
            '<html><body><iframe src="escape-dir/secret.html"></iframe><a href="../../outside/secret.html">x</a></body></html>',
        )
        items = snapshot_artifacts(self.run, {})
        self.assertEqual([item["name"] for item in items], ["index.html"])
        self.assertNotIn(b"host secret", (self.run / "artifacts/workspace/index.html").read_bytes())

    def test_dependency_caches_do_not_consume_artifact_slots(self):
        self.write("src/app.py", "print('app output')")
        self.write("dist/index.html", "<html><body>built app</body></html>")
        self.write("build/client.js", "export const built = true;")
        for directory in ("tmp/uv-cache", "cache", "uv-cache", "caches", "cache-files"):
            self.write(f"{directory}/package/module.py", "print('dependency cache')")
            self.write(f"{directory}/package/package.json", '{"cached":true}')
        case = {"artifact_patterns": ["**/*.py", "**/*.json", "**/*.html", "**/*.js"]}
        with patch("hc.artifacts.MAX_ARTIFACTS", 3):
            items = snapshot_artifacts(self.run, case)
        self.assertEqual(
            {item["path"] for item in items},
            {"workspace/src/app.py", "workspace/dist/index.html", "workspace/build/client.js"},
        )

    def test_a_bulky_folder_cannot_crowd_sources_out_of_a_capped_archive(self):
        # "data" sorts before "service" and "web", so plain walk order would fill the cap with rows.
        for index in range(6):
            self.write(f"data/raw/{index}.json", '{"row": 1}')
        self.write("service/server.py", "print('server')")
        self.write("web/index.html", "<html><body>app</body></html>")
        case = {"artifact_patterns": ["**/*.json", "**/*.py", "**/*.html"]}
        report = {}
        with patch("hc.artifacts.MAX_ARTIFACTS", 4):
            items = snapshot_artifacts(self.run, case, report=report)
        self.assertEqual(
            {item["path"] for item in items},
            {
                "workspace/service/server.py",
                "workspace/web/index.html",
                "workspace/data/raw/0.json",
                "workspace/data/raw/1.json",
            },
        )
        self.assertEqual(report, {"limit": 4, "omitted": 4})

    def test_resnapshot_is_not_crowded_out_by_an_earlier_archive(self):
        for index in range(6):
            self.write(f"data/raw/{index}.json", '{"row": 1}')
            earlier = self.run / "artifacts/workspace/data/raw" / f"{index}.json"
            earlier.parent.mkdir(parents=True, exist_ok=True)
            earlier.write_text('{"row": 1}')
        self.write("service/server.py", "print('server')")
        case = {"artifact_patterns": ["**/*.json", "**/*.py"]}
        with patch("hc.artifacts.MAX_ARTIFACTS", 3):
            items = snapshot_artifacts(self.run, case)
        self.assertIn("workspace/service/server.py", {item["path"] for item in items})

    def test_destination_parent_symlink_is_never_written(self):
        target = self.base / "outside"
        target.mkdir()
        (self.run / "artifacts").mkdir()
        (self.run / "artifacts/workspace").symlink_to(target, target_is_directory=True)
        self.write("result.html", "<html><body>x</body></html>")
        self.assertEqual(snapshot_artifacts(self.run, {}), [])
        self.assertEqual(list(target.iterdir()), [])

    def test_artifact_root_symlink_is_rejected(self):
        (self.run / "artifacts").symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(ValueError):
            snapshot_artifacts(self.run, {})

    def test_size_and_entry_limits(self):
        for name in ("a.html", "b.html", "c.html"):
            self.write(name, "small")
        self.write("large.html", "x" * 30)
        large = self.workspace / "large.html"
        with large.open("wb") as handle:
            handle.truncate(32 * 1024 * 1024 + 1)
        items = snapshot_artifacts(self.run, {})
        self.assertEqual({item["name"] for item in items}, {"a.html", "b.html", "c.html"})
        with patch("hc.artifacts.MAX_ARTIFACTS", 2):
            self.assertEqual(len(snapshot_artifacts(self.run, {})), 2)

    def test_external_artifact_requires_new_or_changed_fingerprint(self):
        external = self.base / "report.html"
        external.write_text("old report")
        case = {"external_artifacts": [str(external)]}
        before = snapshot_external(case)
        self.assertEqual(snapshot_artifacts(self.run, case, before_external=before), [])
        self.assertEqual(snapshot_artifacts(self.run, case), [])
        external.write_text("<html><body>new report</body></html>")
        items = snapshot_artifacts(self.run, case, before_external=before)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["provenance"]["capture"], "changed")
        self.assertTrue(items[0]["path"].startswith("external/"))
        self.assertIn(b"new report", (self.run / "artifacts" / items[0]["path"]).read_bytes())

    def test_new_external_files_and_duplicate_names_have_distinct_paths(self):
        paths = [self.base / "one/report.html", self.base / "two/report.html"]
        case = {"external_artifacts": [str(path) for path in paths]}
        before = snapshot_external(case)
        for index, path in enumerate(paths):
            path.parent.mkdir()
            path.write_text(f"<html><body>{index}</body></html>")
        items = snapshot_artifacts(self.run, case, before_external=before)
        self.assertEqual(len(items), 2)
        self.assertEqual(len({item["path"] for item in items}), 2)
        self.assertTrue(all(item["provenance"]["capture"] == "new" for item in items))

    def test_external_authority_is_exact_tmp_files_not_adjacent_dependencies(self):
        external = self.base / "report.html"
        case = {
            "external_artifacts": [
                str(external),
                "/etc/hosts",
                "/tmp/../etc/hosts",
                "/tmp/*.html",
            ]
        }
        before = snapshot_external(case)
        self.assertEqual(list(before), [str(external)])
        (self.base / "secret.css").write_text("host-secret")
        external.write_text('<html><body><link href="secret.css"></body></html>')
        items = snapshot_artifacts(self.run, case, before_external=before)
        self.assertEqual([item["name"] for item in items], ["report.html"])

    def test_external_symlink_cannot_be_captured(self):
        target = self.base / "secret.html"
        target.write_text("secret")
        link = self.base / "public.html"
        case = {"external_artifacts": [str(link)]}
        before = snapshot_external(case)
        link.symlink_to(target)
        self.assertEqual(snapshot_artifacts(self.run, case, before_external=before), [])

    def test_manifest_fallback_and_literal_argv(self):
        command = ["python", "app.py", "--port", "{port}", "$(touch should-not-exist)"]
        result = load_app_manifest(self.run, {"launch": {"command": command, "kind": "web"}})
        self.assertEqual(result["command"], command)
        self.assertEqual(result["cwd"], str(self.workspace.resolve()))
        self.assertEqual(result["port"], 0)
        self.assertEqual(result["source"], "case")
        self.assertFalse((self.workspace / "should-not-exist").exists())

    def test_model_manifest_overrides_case_metadata(self):
        self.manifest({"command": ["uv", "run", "server.py"], "port": 8765})
        result = load_app_manifest(self.run, {"launch": {"command": ["false"]}})
        self.assertEqual(result["command"], ["uv", "run", "server.py"])
        self.assertEqual(result["port"], 8765)
        self.assertEqual(result["source"], "hardcase-app.json")

    def test_invalid_manifest_does_not_silently_fall_back(self):
        for invalid in (
            {"command": "python app.py"},
            {"command": []},
            {"command": ["python"], "cwd": "../outside"},
            {"command": ["python"], "cwd": "/tmp"},
            {"command": ["python"], "port": True},
            {"command": ["python"], "port": "8000"},
            {"command": ["python"], "port": 65536},
            {"command": ["python"], "kind": "shell"},
        ):
            with self.subTest(invalid=invalid):
                self.manifest(invalid)
                with self.assertRaises(ValueError):
                    load_app_manifest(self.run, {"launch": {"command": ["true"]}})

    def test_manifest_cwd_cannot_cross_symlink(self):
        outside = self.base / "outside"
        (outside / "nested").mkdir(parents=True)
        (self.workspace / "linked").symlink_to(outside, target_is_directory=True)
        self.manifest({"command": ["python"], "cwd": "linked/nested"})
        with self.assertRaises(ValueError):
            load_app_manifest(self.run, {})

    def test_valid_pelican_content_and_truncated_png(self):
        self.write(
            "01_pelican.svg",
            '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0L1 1"/></svg>',
        )
        self.write("01_pelican.png", png())
        case = {
            "id": "01-pelican",
            "artifact_patterns": ["01_pelican.svg", "01_pelican.png"],
        }
        items = snapshot_artifacts(self.run, case)
        self.assertEqual(validate_artifacts(self.run, case, items)["status"], "passed")
        png_item = next(item for item in items if item["name"].endswith(".png"))
        broken = png()[:-5]
        (self.run / "artifacts" / png_item["path"]).write_bytes(broken)
        png_item["sha256"] = hashlib.sha256(broken).hexdigest()
        result = validate_artifacts(self.run, case, items)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(
            next(item for item in result["checks"] if item["name"] == "png_decode")["status"],
            "failed",
        )

    def test_png_correct_checksums_but_bad_pixel_stream_fails(self):
        self.write("result.svg", "<svg><rect width='1' height='1'/></svg>")
        self.write("result.png", png(b""))
        case = {"id": "pelican", "artifact_patterns": ["result.svg", "result.png"]}
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(
            next(item for item in result["checks"] if item["name"] == "png_decode")["status"],
            "failed",
        )

    def test_a_named_svg_gets_checked_without_case_specific_code(self):
        # Moon Vending Machine stayed unverified while only Pelican had an SVG check.
        self.write(
            "13_moon_vending_machine.svg",
            '<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>',
        )
        case = {
            "id": "13-moon-vending-machine",
            "artifact_patterns": ["13_moon_vending_machine.svg"],
        }
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(result["status"], "passed")
        self.assertEqual([check["name"] for check in result["checks"]], ["svg_document"])

    def test_dictate_entry_must_be_an_executable_uv_script(self):
        self.write("03_dictate.py", "print('no shebang or metadata')\n", mode=0o755)
        case = {
            "id": "03-dictate",
            "artifact_patterns": ["03_dictate.py", "**/*.html"],
            "launch": {"command": ["uv", "run", "03_dictate.py"]},
        }
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(
            {check["name"]: check["status"] for check in result["checks"]},
            {"python_compile": "passed", "uv_executable_script": "failed"},
        )
        self.assertEqual(result["status"], "partial")

    def test_a_named_entry_page_is_required_even_when_other_pages_exist(self):
        self.write("index.html", "<!doctype html><html><body>wrong name</body></html>")
        case = {"id": "12-typerace", "artifact_patterns": ["12_typerace.html", "**/*.html"]}
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        checks = {check["name"]: check["status"] for check in result["checks"]}
        self.assertEqual(checks["html_document:12_typerace.html"], "missing")
        self.assertEqual(checks["html_document:index.html"], "passed")
        self.assertEqual(result["status"], "partial")

    def test_entry_page_needs_the_relative_files_it_loads(self):
        self.write(
            "16_drag.html",
            '<html><body><link rel="stylesheet" href="drag.css"><script src="drag.js"></script>'
            '<script src="https://cdn.example/x.js"></script><img src="/served-by-app.png">'
            "</body></html>",
        )
        self.write("drag.css", "body {}")
        case = {"id": "16-drag", "artifact_patterns": ["16_drag.html", "**/*.css", "**/*.js"]}
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        entry = result["checks"][0]
        self.assertEqual(entry["status"], "failed")
        self.assertIn("drag.js", entry["detail"])
        self.assertNotIn("drag.css", entry["detail"])
        self.assertNotIn("served-by-app", entry["detail"])
        self.write("drag.js", "console.log('drag')")
        shutil.rmtree(self.run / "artifacts")
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(result["status"], "passed", result)

    def test_html_fragments_are_not_judged_as_documents(self):
        self.write("src/body.html", '<div id="app"><canvas></canvas></div>')
        self.write("dist/index.html", "<!doctype html><p>no body element</p>")
        case = {"id": "07-bits", "artifact_patterns": ["**/*.html"]}
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(
            [(check["name"], check["status"]) for check in result["checks"]],
            [("html_document:dist/index.html", "failed")],
        )

    def test_customers_csv_needs_its_thousand_rows(self):
        rows = "".join(f"{index},c{index},Name\n" for index in range(1, 1000))
        self.write("customers-1000.csv", "Index,Customer Id,First Name\n" + rows)
        self.write("customers.html", "<html><body>dashboard</body></html>")
        case = {
            "id": "04-customers",
            "artifact_patterns": ["customers.html", "customers-1000.csv", "**/customers-1000.csv"],
        }
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        table = next(check for check in result["checks"] if check["name"] == "csv_table")
        self.assertEqual(table["status"], "failed")
        self.assertIn("999 data rows, expected 1000", table["detail"])

    def test_language_model_lab_needs_a_wasm_module_with_function_bodies(self):
        self.write(
            "15_language_model_lab.html", '<html><body><script src="lab.js"></script></body></html>'
        )
        self.write("lab.js", "WebAssembly.instantiateStreaming(fetch('lab.wasm'))")
        self.write("lab.wasm", b"\x00asm\x01\x00\x00\x00")
        case = {
            "id": "15-language-model-lab",
            "artifact_patterns": ["15_language_model_lab.html", "**/*.js", "**/*.wasm"],
        }
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        module = next(
            check for check in result["checks"] if check["name"] == "wasm_module:lab.wasm"
        )
        self.assertEqual(module["status"], "failed")
        self.assertIn("no function bodies", module["detail"])
        # Type, function, and code sections for one empty function.
        body = b"\x01\x04\x01\x60\x00\x00" + b"\x03\x02\x01\x00" + b"\x0a\x04\x01\x02\x00\x0b"
        self.write("lab.wasm", b"\x00asm\x01\x00\x00\x00" + body)
        shutil.rmtree(self.run / "artifacts")
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(result["status"], "passed", result)

    def test_an_invalid_launch_manifest_fails_validation(self):
        self.write("10_rocket.html", "<html><body>rocket</body></html>")
        self.manifest({"command": "python -m http.server"})
        case = {"id": "10-rocket", "artifact_patterns": ["10_rocket.html", "hardcase-app.json"]}
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        manifest = next(check for check in result["checks"] if check["name"] == "app_manifest")
        self.assertEqual(manifest["status"], "failed")
        self.assertIn("argv", manifest["detail"])
        self.assertEqual(result["status"], "partial")

    def test_lamp_executable_metadata_and_python_semantics(self):
        prefix = '#!/usr/bin/env -S uv run --script\n# /// script\n# requires-python = ">=3.11"\n# dependencies = []\n# ///\n'
        self.write("02_lamp.py", prefix + "print('lamp')\n", mode=0o755)
        case = {"id": "02-lamp", "artifact_patterns": ["02_lamp.py"]}
        items = snapshot_artifacts(self.run, case)
        self.assertEqual(validate_artifacts(self.run, case, items)["status"], "passed")
        target = self.run / "artifacts" / items[0]["path"]
        target.write_text(prefix + "return 1\n")
        items[0]["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
        result = validate_artifacts(self.run, case, items)
        self.assertEqual(
            next(item for item in result["checks"] if item["name"] == "python_compile")["status"],
            "failed",
        )
        target.chmod(0o644)
        result = validate_artifacts(self.run, case, items)
        self.assertEqual(
            next(item for item in result["checks"] if item["name"] == "uv_executable_script")[
                "status"
            ],
            "failed",
        )

    def test_html_baseline_does_not_claim_browser_validation(self):
        self.write(
            "report.html",
            "<html><body><script>throw new Error('not run')</script></body></html>",
        )
        case = {"id": "report", "artifact_patterns": ["report.html"]}
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(result["status"], "passed")
        self.assertIn("browser", result["checks"][0]["detail"].lower())
        self.assertIn("unverified", result["checks"][0]["detail"])

    def test_app_discovery_globs_do_not_make_static_html_mandatory(self):
        self.write("app.py", "print('HTML is generated dynamically')")
        case = {"id": "web-app", "artifact_patterns": ["**/*.py", "**/*.html"]}
        result = validate_artifacts(self.run, case, snapshot_artifacts(self.run, case))
        self.assertEqual(result["status"], "unverified")

    def test_validation_rejects_traversal_in_supplied_metadata(self):
        (self.run / "artifacts").mkdir()
        result = validate_artifacts(
            self.run, {"id": "pelican"}, [{"name": "x.svg", "path": "../../secret.svg"}]
        )
        self.assertEqual(result["checks"][0]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
