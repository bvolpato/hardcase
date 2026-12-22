#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright>=1.50,<2"]
# ///
"""Read-only browser QA of the live workbench. Never submits model runs."""

import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import Error, expect, sync_playwright

ROUTES = {
    "results": "/",
    "cases": "/cases",
    "runs": "/runs",
    "compare": "/compare",
    "costs": "/costs",
    "harnesses": "/harnesses",
}
IMAGE_PATH = re.compile(r"\.(png|jpe?g|webp|gif|avif|svg)$", re.IGNORECASE)


def fetch(url):
    with urlopen(url, timeout=30) as response:
        return json.load(response)


def budget(seconds):
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    return f"{seconds // 60}m" if seconds % 60 == 0 else f"{seconds}s"


def number_text(value):
    """Matches JavaScript String(number) for the rates shown in the pricing form."""
    return str(int(value)) if float(value).is_integer() else str(value)


def all_artifacts(run):
    seen, result = set(), []
    for artifact in run.get("artifacts", []) + run.get("evidence", []):
        key = artifact.get("url") or artifact.get("id") or artifact.get("path")
        if key and key not in seen:
            seen.add(key)
            result.append(artifact)
    return result


def assert_no_overflow(page, label):
    dimensions = page.evaluate(
        "({width: innerWidth, scrollWidth: document.documentElement.scrollWidth})"
    )
    assert dimensions["scrollWidth"] <= dimensions["width"] + 2, f"Horizontal overflow: {label}"


def open_hero(page, container, run):
    """Clicks a loaded hero and checks the preview dialog shows the same saved file."""
    container.scroll_into_view_if_needed()
    image = container.locator("img").first
    expect(image).to_have_js_property("complete", True)
    assert image.evaluate("image => image.naturalWidth") > 0
    button = container.locator("button[data-artifact-index]")
    expect(button).to_be_enabled()
    assert button.get_attribute("data-run-id") == run["id"]
    index = int(button.get_attribute("data-artifact-index"))
    expected = all_artifacts(run)[index]["url"]
    assert image.get_attribute("src") == expected
    location = page.url
    button.click()
    dialog = page.get_by_role("dialog")
    expect(dialog.locator("img")).to_have_attribute("src", expected)
    expect(dialog.get_by_role("link", name="Open original")).to_have_attribute("href", expected)
    assert page.url == location, "Opening an image must not navigate"
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    return index


def find_run(page, url, runs, *, hero):
    """The first run whose detail page does (or does not) render a hero image."""
    for run in runs[:10]:
        page.goto(f"{url}/#/runs/{run['id']}?tab=output", wait_until="networkidle")
        page.get_by_role("tab", name=re.compile("^Output")).wait_for()
        if (page.locator("[data-hero=detail]").count() > 0) == hero:
            return run
    return None


def verify_run_previews(page, data, url, output, checks):
    """Exercises exact-run images and row navigation without opening generated HTML."""
    has_image = [
        run
        for run in data["runs"]
        if any(IMAGE_PATH.search(artifact.get("path") or "") for artifact in all_artifacts(run))
    ]
    target = find_run(
        page, url, [run for run in has_image if run["status"] == "completed"], hero=True
    )
    noncompleted = find_run(
        page, url, [run for run in has_image if run["status"] != "completed"], hero=True
    )
    empty = next(
        (run for run in data["runs"] if run["status"] == "failed" and run not in has_image),
        None,
    )
    fixtures = [run for run in (target, noncompleted, empty) if run is not None]
    for width in (1440, 390):
        page.set_viewport_size({"width": width, "height": 1000})
        for run in fixtures:
            page.goto(f"{url}/#/runs/{run['id']}?tab=output", wait_until="networkidle")
            page.get_by_text(run["id"], exact=True).wait_for()
            if run is empty:
                assert page.locator("[data-hero=detail]").count() == 0
                detail_index = None
            else:
                detail_index = open_hero(page, page.locator("[data-hero=detail]"), run)
            page.goto(f"{url}/#/runs?case={run['case_id']}", wait_until="networkidle")
            row = page.locator(f'tr[data-run-id="{run["id"]}"]')
            thumbnail = row.locator("[data-hero=thumbnail]")
            thumbnail.scroll_into_view_if_needed()
            bounds = thumbnail.bounding_box()
            assert bounds and bounds["width"] >= (160 if width == 1440 else 120), (
                f"Run preview is too small at {width}px"
            )
            assert_no_overflow(page, f"run list at {width}px")
            if run is empty:
                assert thumbnail.locator("img").count() == 0
                expect(thumbnail.locator("button")).to_be_disabled()
            else:
                assert open_hero(page, thumbnail, run) == detail_index
            row.locator("td").nth(1).click()
            expect(page).to_have_url(f"{url}/#/runs/{run['id']}")
            assert_no_overflow(page, f"run {run['id']} at {width}px")
            checks.append(
                {
                    "check": "run_image_preview_and_row_navigation",
                    "width": width,
                    "run_id": run["id"],
                    "process_status": run["status"],
                    "artifact_index": detail_index,
                    "empty_placeholder": run is empty,
                    "passed": True,
                }
            )
        page.screenshot(path=str(output / f"run-preview-check-{width}.png"))


def card_ids(page):
    return set(
        page.locator("[data-case-id]").evaluate_all(
            "cards => cards.map(card => card.dataset.caseId)"
        )
    )


def tagged(cases, tag):
    return {case["id"] for case in cases if tag in case.get("tags", [])}


def verify_catalog(page, data, url, checks):
    cases = data["cases"]
    page.goto(url + "/#/cases", wait_until="networkidle")
    page.get_by_label("Search cases").fill("pelican")
    matching = {
        case["id"]
        for case in cases
        if "pelican"
        in " ".join(
            [case["id"], case.get("title") or "", case.get("summary") or "", *case.get("tags", [])]
        ).lower()
    }
    expect(page.locator("[data-case-id]")).to_have_count(len(matching))
    assert card_ids(page) == matching
    checks.append({"check": "case_search", "matches": sorted(matching), "passed": True})

    page.get_by_label("Search cases").fill("")
    page.locator('main [data-tag="toy"]').click()
    expect(page.locator("[data-case-id]")).to_have_count(len(tagged(cases, "toy")))
    assert card_ids(page) == tagged(cases, "toy")
    page.locator('main [data-tag="toy"]').click()
    page.locator('main [data-tag="public-data"]').click()
    expect(page.locator("[data-case-id]")).to_have_count(len(tagged(cases, "public-data")))
    exclude_internal = page.get_by_label("Exclude internal data")
    exclude_internal.click()
    expect(exclude_internal).to_be_checked()
    public_cases = {
        case["id"]
        for case in cases
        if case["id"] in tagged(cases, "public-data")
        and "internal-data" not in case.get("tags", [])
        and case.get("data_scope") != "internal"
    }
    expect(page.locator("[data-case-id]")).to_have_count(len(public_cases))
    assert card_ids(page) == public_cases
    checks.append({"check": "toy_and_public_tag_selection", "passed": True})


def verify_run_dialog(page, data, url, output, checks):
    toy_cases = [case for case in data["cases"] if "toy" in case.get("tags", [])]
    page.goto(url + "/#/", wait_until="networkidle")
    page.get_by_role("button", name="New run").first.click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("button", name=re.compile("^Launch"))).to_be_disabled()
    dialog.locator('[data-tag="toy"]').click()
    selected = dialog.locator('input[name="case"]:checked').evaluate_all(
        "inputs => inputs.map(input => input.value)"
    )
    assert set(selected) == {case["id"] for case in toy_cases}
    listing = dialog.inner_text()
    for case in toy_cases:
        assert budget(case["timeout_seconds"]) in listing
    expect(dialog.get_by_role("button", name=re.compile("^Launch"))).to_be_enabled()
    page.screenshot(path=str(output / "new-run.png"), full_page=True)
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_have_count(0)
    checks.append({"check": "run_dialog_requires_selection", "passed": True})


def verify_pricing(page, url, output, checks, expected_errors):
    original = fetch(url + "/api/pricing")
    models = original.get("models", original)
    model = next(
        (name for name, price in models.items() if price.get("input_per_million") is not None), None
    )
    if model is None:
        return
    page.goto(url + "/#/costs", wait_until="networkidle")
    page.locator(f'[data-model="{model}"]').click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_label("Uncached input · USD / 1M")).to_have_value(
        number_text(models[model]["input_per_million"])
    )
    with page.expect_response(lambda response: "/api/pricing/lookup?" in response.url) as lookup:
        dialog.get_by_role("button", name="Look up catalog rates").click()
    response = lookup.value
    if response.status == 400:
        detail = response.json().get("detail", "")
        assert detail.startswith(
            ("No exact genai-prices catalog entry", "Unknown catalog provider")
        ), detail
        expected_errors.add(response.url)
    else:
        assert response.ok, f"Catalog lookup returned HTTP {response.status}"
    dialog.get_by_text("Catalog rates loaded").or_(dialog.get_by_role("alert")).wait_for()
    if response.status == 400:
        expect(dialog.get_by_role("alert")).to_contain_text(detail)
    page.screenshot(path=str(output / "pricing-editor.png"), full_page=True)
    dialog.get_by_role("button", name="Cancel").click()
    assert fetch(url + "/api/pricing") == original
    checks.append(
        {
            "check": "catalog_pricing_preview_does_not_overwrite_manual_rates",
            "model": model,
            "passed": True,
        }
    )


def verify_artifact_and_prompt(page, data, url, output, checks):
    finished = next(
        (run for run in data["runs"] if run.get("artifacts") and run["status"] == "completed"), None
    )
    if finished is None:
        return
    page.goto(f"{url}/#/runs/{finished['id']}?tab=output", wait_until="networkidle")
    preview = page.locator("[data-artifact-kind] button, button[title^='Preview ']").first
    preview.click()
    dialog = page.get_by_role("dialog")
    dialog.wait_for()
    if dialog.locator("img").count():
        for image in dialog.locator("img").all():
            expect(image).to_have_js_property("complete", True)
            assert image.evaluate("image => image.naturalWidth") > 0
    elif dialog.locator("pre").count():
        expect(dialog.locator("pre")).to_have_text(re.compile(r"[\s\S]{31,}"))
    else:
        expect(dialog.locator("iframe, video")).to_have_count(1)
    page.screenshot(path=str(output / "artifact-preview.png"), full_page=True)
    page.keyboard.press("Escape")
    page.get_by_role("tab", name="Prompt").click()
    # Runs before the prompt was relaxed name the model as a rule; newer runs name it as a suggestion.
    expected = re.compile("(You should use|Hardcase selected) " + re.escape(finished["model"]))
    expect(page.get_by_role("tabpanel").locator("pre")).to_contain_text(expected)
    checks.append(
        {
            "check": "real_artifact_and_exact_model_snapshot",
            "run_id": finished["id"],
            "passed": True,
        }
    )


def verify_inline_pdf(page, data, url, checks):
    """Read the saved field guide, then download the original only on request."""
    sample = next(
        (
            (run, artifact)
            for run in data["runs"]
            if run["case_id"] == "21-firecracker-field-guide" and run["status"] == "completed"
            for artifact in run.get("artifacts", [])
            if artifact.get("path", "").endswith("/21_firecracker.pdf") and artifact.get("sha256")
        ),
        None,
    )
    if not sample:
        return
    run, artifact = sample
    downloads = []

    def downloaded(item):
        downloads.append(item)

    page.on("download", downloaded)
    try:
        page.goto(f"{url}/#/runs/{run['id']}?tab=output", wait_until="domcontentloaded")
        page.get_by_role("button", name="Preview 21_firecracker.pdf", exact=True).click()
        dialog = page.get_by_role("dialog")
        reader = dialog.locator("iframe").content_frame
        expect(reader.locator('.page[data-page-number="1"] canvas').first).to_be_visible(
            timeout=20000
        )
        reader.get_by_role("button", name="Next page").click()
        expect(reader.get_by_role("spinbutton", name="Page", exact=True)).to_have_value("2")
        expect(reader.locator('.page[data-page-number="2"] canvas').first).to_be_visible(
            timeout=20000
        )
        assert not downloads, "Reading a PDF must not trigger a download"
        with page.expect_download() as saved:
            reader.get_by_role("link", name="Download PDF").click()
        try:
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "download.pdf"
                saved.value.save_as(path)
                with path.open("rb") as file:
                    assert hashlib.file_digest(file, "sha256").hexdigest() == artifact["sha256"]
        finally:
            saved.value.delete()
        dialog.get_by_role("button", name="Close", exact=True).click()
        checks.append(
            {"check": "inline_pdf_and_optional_download", "run_id": run["id"], "passed": True}
        )
    finally:
        page.remove_listener("download", downloaded)


def verify_artifact_print_permission(page, data, url, checks):
    """Native dialogs probe the sandbox permission also required by window.print()."""
    run = next(
        (
            run
            for run in data["runs"]
            if run["status"] == "completed"
            and (run.get("presentation", {}).get("target") or {}).get("mime") == "text/html"
        ),
        None,
    )
    if run is None:
        return
    artifact = run["presentation"]["target"]
    dialogs = []
    dismissed_elsewhere = []

    def dismiss(dialog):
        dialogs.append(dialog.type)
        try:
            dialog.dismiss()
        except Error as error:
            if "No dialog is showing" not in str(error):
                raise
            # Another CDP client can dismiss the same dialog first on shared Chrome.
            dismissed_elsewhere.append(dialog.type)

    direct = page.context.new_page()
    direct.on("dialog", dismiss)
    try:
        response = direct.goto(artifact["url"], wait_until="networkidle")
        assert response.ok
        assert direct.evaluate("() => window.confirm('Hardcase sandbox QA')") is False
        assert dialogs == ["confirm"], "Direct saved output blocks native print/modal permission"
    finally:
        direct.close()

    dialogs.clear()
    page.on("dialog", dismiss)
    try:
        page.goto(f"{url}/#/runs/{run['id']}?tab=output", wait_until="networkidle")
        name = artifact.get("name") or artifact["path"].rsplit("/", 1)[-1]
        page.get_by_role("button", name=f"Preview {name}", exact=True).click()
        iframe = page.get_by_role("dialog").locator("iframe")
        expect(iframe).to_have_attribute("src", artifact["url"])
        frame = iframe.element_handle().content_frame()
        frame.wait_for_load_state("networkidle")
        assert frame.evaluate("() => window.confirm('Hardcase sandbox QA')") is False
        assert dialogs == ["confirm"], "Saved-output preview blocks native print/modal permission"
        page.keyboard.press("Escape")
    finally:
        page.remove_listener("dialog", dismiss)
    checks.append(
        {
            "check": "artifact_native_print_modal_permission",
            "run_id": run["id"],
            "dismissed_by_other_cdp_client": len(dismissed_elsewhere),
            "passed": True,
        }
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8420")
    args = parser.parse_args()
    output = Path(__file__).resolve().parents[1] / ".hardcase" / "qa"
    output.mkdir(parents=True, exist_ok=True)
    data = fetch(args.url + "/api/overview")
    errors, checks, expected_errors = [], [], set()
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(
            os.environ.get("HARDCASE_BROWSER_CDP_URL", "http://127.0.0.1:9334")
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 1000}, device_scale_factor=1
        )
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append({"text": str(error), "url": ""}))
        page.on(
            "console",
            lambda message: (
                errors.append({"text": message.text, "url": message.location.get("url", "")})
                if message.type == "error"
                else None
            ),
        )
        try:
            for name, path in ROUTES.items():
                response = page.goto(args.url + "/#" + path, wait_until="networkidle")
                page.locator("[data-connected=true]").wait_for(timeout=10_000)
                page.locator("main h1").first.wait_for()
                if name == "compare":
                    expect(page.get_by_role("button", name="Models", exact=True)).to_have_attribute(
                        "aria-pressed", "true"
                    )
                assert_no_overflow(page, name)
                page.set_viewport_size({"width": 390, "height": 844})
                assert_no_overflow(page, f"mobile {name}")
                page.set_viewport_size({"width": 1440, "height": 1000})
                if name == "compare" and data["runs"]:
                    page.get_by_role("button", name="Attempts", exact=True).click()
                    rows = {run["id"]: run for run in data["runs"]}
                    left_id = page.get_by_label("Attempt A").input_value()
                    right_id = page.get_by_label("Attempt B").input_value()
                    if left_id and right_id:
                        left, right = rows[left_id], rows[right_id]
                        assert left["case_id"] == right["case_id"], (
                            "Fresh comparison selected unrelated cases"
                        )
                        fields = ("harness", "model", "effort")
                        assert tuple(left.get(key) for key in fields) != tuple(
                            right.get(key) for key in fields
                        ), "Fresh comparison selected the same execution configuration"
                        checks.append(
                            {
                                "check": "comparable_initial_pair",
                                "case_id": left["case_id"],
                                "run_ids": [left_id, right_id],
                                "passed": True,
                            }
                        )
                    page.get_by_role("button", name="Add third attempt").click()
                    expect(page.get_by_label("Attempt C", exact=True)).to_have_count(1)
                    page.set_viewport_size({"width": 390, "height": 844})
                    assert_no_overflow(page, "three-way mobile comparison")
                    page.set_viewport_size({"width": 1440, "height": 1000})
                    assert_no_overflow(page, "three-way desktop comparison")
                    page.get_by_role("button", name="Remove third attempt").click()
                    expect(page.get_by_label("Attempt C", exact=True)).to_have_count(0)
                    checks.append({"check": "three_way_comparison", "passed": True})
                    page.get_by_role("button", name="Models", exact=True).click()
                page.screenshot(path=str(output / f"{name}.png"), full_page=True)
                checks.append(
                    {
                        "view": name,
                        "title": page.title(),
                        "http_status": response.status if response else 200,
                    }
                )
            verify_catalog(page, data, args.url, checks)
            verify_run_dialog(page, data, args.url, output, checks)
            verify_pricing(page, args.url, output, checks, expected_errors)
            verify_artifact_and_prompt(page, data, args.url, output, checks)
            verify_run_previews(page, data, args.url, output, checks)
            verify_inline_pdf(page, data, args.url, checks)
            verify_artifact_print_permission(page, data, args.url, checks)
            page.set_viewport_size({"width": 390, "height": 844})
            page.goto(args.url + "/#/cases", wait_until="networkidle")
            page.screenshot(path=str(output / "mobile.png"), full_page=True)
            assert_no_overflow(page, "mobile cases")
            checks.append({"check": "mobile_layout", "passed": True})
        finally:
            page.close()
            context.close()
            browser.close()
    errors = [
        item
        for item in errors
        if not (
            item["url"] in expected_errors and item["text"].startswith("Failed to load resource:")
        )
    ]
    report = {
        "checks": checks,
        "errors": errors,
        "expected_http_errors": sorted(expected_errors),
        "passed": not errors,
    }
    (output / "browser-checks.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
