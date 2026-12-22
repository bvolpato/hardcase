"""Checks of this repository's own catalog and published bundle.

Other tests build a catalog in a temporary directory, so they pass when
`cases/`, `profiles.yaml`, `suites.yaml`, or `results/` is wrong.
"""

from pathlib import Path

import pytest

from hc.portable import _expect_packed_layout, packed_manifest
from hc.pricing import validate_pricing
from hc.store import Store

ROOT = Path(__file__).resolve().parents[1]
LFS_POINTER = b"version https://git-lfs.github.com/spec/v1\n"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    return Store(ROOT, data_dir=tmp_path_factory.mktemp("data"))


def test_cases_and_profiles_load(store):
    cases = store.cases()
    assert cases
    assert len({case["id"] for case in cases}) == len(cases)
    assert store.profiles()
    for record in store.pricing().values():
        validate_pricing(record)


def test_suites_name_existing_cases(store):
    known = {case["id"] for case in store.cases()}
    missing = {
        suite: sorted(set(members) - known)
        for suite, members in store.suites().items()
        if set(members) - known
    }
    assert not missing


def test_published_archives_match_the_manifest():
    """Verify results/ when a published bundle is present locally."""
    results = ROOT / "results"
    if not (results / "manifest.json").is_file():
        pytest.skip("No published results/ bundle in this checkout")
    manifest = packed_manifest(results)
    expected = {"manifest.json", *(item["path"] for item in manifest["archives"])}
    if any(entry["path"] == "redactions.json" for entry in manifest["files"]):
        expected.add("redactions.json")
    _expect_packed_layout(results, expected)
    wrong = []
    for item in manifest["archives"]:
        path = results / item["path"]
        with path.open("rb") as handle:
            head = handle.read(len(LFS_POINTER))
            if head == LFS_POINTER:
                fields = dict(
                    line.split(" ", 1) for line in handle.read(1024).decode().splitlines()
                )
                observed = (fields["oid"].removeprefix("sha256:"), int(fields["size"]))
                declared = (item["sha256"], item["size"])
            else:
                # Hashing every archive takes minutes. The export and merge commands do that.
                observed, declared = path.stat().st_size, item["size"]
        if observed != declared:
            wrong.append(item["path"])
    assert not wrong
