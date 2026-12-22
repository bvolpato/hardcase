import ctypes
import errno
import os
import signal
import subprocess
import sys
import time

import psutil
import pytest

from hc import process_table
from hc import runtime as runtime_module

# A child with a grandchild, and a zombie that its parent never collects.
TREE = """
import os, time
if os.fork() == 0:
    if os.fork() == 0:
        time.sleep(60)
        os._exit(0)
    time.sleep(60)
    os._exit(0)
if os.fork() == 0:
    os._exit(0)
print("ready", flush=True)
time.sleep(60)
"""


@pytest.fixture
def tree():
    process = subprocess.Popen(
        [sys.executable, "-c", TREE],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        start_new_session=True,
        text=True,
    )
    assert process.stdout.readline().strip() == "ready"
    root = psutil.Process(process.pid)
    deadline = time.monotonic() + 10
    while len(root.children(recursive=True)) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    yield root
    os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=5)
    process.stdout.close()


def expected_pids(root):
    return {process.pid for process in root.children(recursive=True)}


def live_pids(root):
    return {root.pid} | {
        process.pid
        for process in root.children(recursive=True)
        if process.status() != psutil.STATUS_ZOMBIE
    }


@pytest.fixture(params=["native", "psutil"])
def platform_path(request, monkeypatch):
    if request.param == "psutil":
        monkeypatch.setattr(process_table, "_LIBPROC", None)
    elif process_table._LIBPROC is None:
        pytest.skip("This platform has no native process listing")


def test_descendants_match_psutil(tree, platform_path):
    assert {process.pid for process in process_table.descendants(tree)} == expected_pids(tree)


def test_group_pids_include_every_live_member(tree, platform_path):
    members = set(process_table.group_pids(tree.pid))
    assert live_pids(tree) <= members <= {tree.pid} | expected_pids(tree)


def test_tree_pids_list_the_whole_tree(tree, platform_path):
    pids = process_table.tree_pids(tree.pid)
    if process_table._LIBPROC is None:
        assert pids is None
    else:
        assert pids == {tree.pid} | expected_pids(tree)


def test_group_processes_exclude_zombies(tree, platform_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_owned_members", lambda app: [{"pid": tree.pid}])
    processes = runtime_module._group_processes({"pgid": tree.pid})
    assert tree.pid in {process.pid for process in processes}
    assert len(processes) == 3
    assert all(process.status() != psutil.STATUS_ZOMBIE for process in processes)


def denied_always(target, buffer, size):
    ctypes.set_errno(errno.EPERM)
    return 0


def denied_after_size_query(target, buffer, size):
    if buffer is None:
        return 100
    ctypes.set_errno(errno.EPERM)
    return 0


@pytest.mark.parametrize("function", [denied_always, denied_after_size_query])
def test_denied_listing_is_not_an_empty_list(function):
    assert process_table._read_pids(function, 1) is None


@pytest.mark.parametrize("function", [denied_always, denied_after_size_query])
def test_denied_listing_falls_back_to_psutil(tree, monkeypatch, function):
    monkeypatch.setattr(process_table, "_LIBPROC", (function, function))
    assert {process.pid for process in process_table.descendants(tree)} == expected_pids(tree)
    assert process_table.tree_pids(tree.pid) is None
    assert live_pids(tree) <= set(process_table.group_pids(tree.pid))


def test_empty_listing_is_an_empty_list():
    def no_children(target, buffer, size):
        ctypes.set_errno(0)
        return 100 if buffer is None else 0

    assert process_table._read_pids(no_children, 1) == []


def test_full_buffer_is_read_again_with_more_room():
    pids = [10, 11, 12, 13, 14]

    def truncating(target, buffer, size):
        if buffer is None:
            return 2
        written = min(size // ctypes.sizeof(ctypes.c_int), len(pids))
        buffer[:written] = pids[:written]
        return written

    assert process_table._read_pids(truncating, 1) == pids
