"""Read parts of the process table without inspecting every process.

On macOS, psutil's ``children()`` asks the kernel about one process at a time. Each of those
requests walks the whole process list while it holds a lock that the rest of the system also needs.
libproc answers "children of this PID" and "members of this group" with one walk each.

Other platforms use psutil, and macOS falls back to it when libproc does not answer.
"""

from __future__ import annotations

import ctypes
import os
import sys

import psutil

_READ_ATTEMPTS = 4


def _load_libproc():
    if sys.platform != "darwin":
        return None
    try:
        library = ctypes.CDLL(None, use_errno=True)
        functions = library.proc_listchildpids, library.proc_listpgrppids
    except (OSError, AttributeError):
        return None
    for function in functions:
        function.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        function.restype = ctypes.c_int
    return functions


_LIBPROC = _load_libproc()


def _read_pids(function, target: int) -> list[int] | None:
    """Return the PIDs that a libproc call lists, or None when it does not answer.

    libproc reports a denied request, for example from a sandbox, as 0 with errno set. That 0 must
    not read as "no processes". The size query returns the process count plus some slack, so 0
    from it always means failure.
    """
    capacity = function(target, None, 0)
    for _ in range(_READ_ATTEMPTS):
        if capacity <= 0:
            return None
        buffer = (ctypes.c_int * capacity)()
        ctypes.set_errno(0)
        count = function(target, buffer, ctypes.sizeof(buffer))
        if count < 0 or (count == 0 and ctypes.get_errno()):
            return None
        # The kernel truncates to the buffer without an error, so a full buffer can hide PIDs.
        if count < capacity:
            return buffer[:count]
        capacity *= 2
    return None


def _child_pids(pid: int) -> list[int] | None:
    if _LIBPROC is None:
        return None
    return _read_pids(_LIBPROC[0], pid)


def tree_pids(root: int, *, limit: int | None = None) -> set[int] | None:
    """Return root and the PIDs below it, or None when this host cannot list children.

    This reads no process details, so it only shows whether the membership of a tree changed.
    """
    seen: set[int] = set()
    stack = [root]
    while stack and (limit is None or len(seen) < limit):
        pid = stack.pop()
        if pid in seen:
            continue
        children = _child_pids(pid)
        if children is None:
            return None
        seen.add(pid)
        stack.extend(children)
    return seen


def descendants(root: psutil.Process) -> list[psutil.Process]:
    """Return the same processes as ``root.children(recursive=True)``.

    A child older than root can only be a reused PID, so this skips it and everything below it.
    """
    root_birth = root.create_time()
    found = []
    seen = set()
    stack = [root.pid]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        children = _child_pids(pid)
        if children is None:
            return root.children(recursive=True)
        for child_pid in children:
            try:
                child = psutil.Process(child_pid)
                if root_birth <= child.create_time():
                    found.append(child)
                    stack.append(child_pid)
            except psutil.Error:
                continue
    return found


def group_pids(pgid: int) -> list[int]:
    """Return the PIDs in a process group. Zombies may appear, so callers must filter them."""
    if _LIBPROC is not None:
        pids = _read_pids(_LIBPROC[1], pgid)
        if pids is not None:
            return pids
    members = []
    for pid in psutil.pids():
        try:
            if os.getpgid(pid) == pgid:
                members.append(pid)
        except OSError:
            continue
    return members
