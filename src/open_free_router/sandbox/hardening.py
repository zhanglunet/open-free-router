"""PRD-079/T4: resource limits for the local sandbox backend.

Uses the stdlib ``resource`` module (``RLIMIT_CPU`` / ``RLIMIT_AS``) via a
``preexec_fn`` that runs in the child *before* exec:

- ``RLIMIT_CPU``: CPU-seconds budget. The soft limit is set to ``cpu_s``
  and the hard limit a few seconds later, so exhaustion is delivered as
  ``SIGXCPU`` (deterministic, detectable) rather than SIGKILL.
- ``RLIMIT_AS``: virtual-address-space cap. ``malloc`` failures surface in
  the child as ``MemoryError`` (exit 1), which the parent detects.
  Not used on macOS, see below.

macOS memory cap: every process there already maps far more virtual address
space than any sensible budget (the dyld shared cache), so the kernel refuses
the ``RLIMIT_AS`` call and the child would die before running any code.
``MemoryWatchdog`` replaces it: a parent-side thread samples the memory the
child's process group really uses and SIGKILLs the group once it is over
budget. If memory cannot be measured, the run is refused, never left uncapped.

The ``preexec_fn`` also calls ``os.setsid()`` itself -- CPython forbids
combining ``start_new_session=True`` with a custom ``preexec_fn``, and
``setsid()`` gives the same new-session/new-process-group semantics, so
the timeout path's ``os.killpg()`` keeps working unchanged.

Kill classification is best-effort and documented as such:
- returncode ``-SIGXCPU`` -> ``"cpu"``
- killed by ``MemoryWatchdog`` -> ``"memory"`` (known, not inferred)
- ``"MemoryError"`` in stderr (and not a timeout kill) -> ``"memory"``
- anything else -> ``None`` (unknown / not a resource kill)

Honest limits of this layer (T1 "accidents, not adversaries"):
- ``RLIMIT_AS`` caps *virtual* address space, not RSS; a fork bomb is
  bounded by the timeout kill, not by these limits.
- ``MemoryWatchdog`` samples, so a program that allocates and exits between
  two samples goes unnoticed, and a fast one can briefly overshoot.
- A child that re-``setsid()``s itself escapes the process-group kill,
  same as the T2 timeout path.
"""
from __future__ import annotations

import ctypes
import os
import signal
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass

try:
    import resource as _resource
except ImportError:  # non-POSIX (e.g. Windows): no rlimits available
    _resource = None

#: Grace period between the CPU soft limit (SIGXCPU) and the hard limit
#: (SIGKILL), so exhaustion is always observed as SIGXCPU first.
CPU_HARD_GRACE_S = 5.0

#: How often ``MemoryWatchdog`` samples the child's process group.
MEMORY_POLL_INTERVAL_S = 0.02


class ResourceLimitUnsupportedError(Exception):
    """Resource limits were configured but the platform cannot enforce
    them (needs the POSIX ``resource`` module / ``os.setsid``)."""


@dataclass(frozen=True)
class ResourceLimits:
    """CPU/memory budgets for one sandboxed execution.

    ``None`` disables that dimension. Values must be positive when set.
    """

    cpu_s: float | None = None
    memory_mb: float | None = None

    def validate(self) -> None:
        if _resource is None or not hasattr(os, "setsid"):
            raise ResourceLimitUnsupportedError(
                "resource limits need a POSIX platform (resource/os.setsid)")
        for name, value in (("cpu_s", self.cpu_s), ("memory_mb", self.memory_mb)):
            if value is not None and (not isinstance(value, (int, float))
                                      or value <= 0):
                raise ValueError(f"{name} must be a positive number or None, "
                                 f"got {value!r}")
        if self.needs_memory_watchdog and darwin_group_memory_bytes(
                os.getpgrp()) <= 0:
            raise ResourceLimitUnsupportedError(
                "cannot measure process memory on this macOS version; "
                "set memory_limit_mb = 0 to run without a memory limit")

    @property
    def enabled(self) -> bool:
        return self.cpu_s is not None or self.memory_mb is not None

    @property
    def needs_memory_watchdog(self) -> bool:
        """True when the memory cap must be enforced from the parent."""
        return self.memory_mb is not None and sys.platform == "darwin"


class _RUsageInfoV0(ctypes.Structure):
    """``struct rusage_info_v0`` from macOS ``<sys/resource.h>``."""

    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64) for name in (
            "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups",
            "ri_interrupt_wkups", "ri_pageins", "ri_wired_size",
            "ri_resident_size", "ri_phys_footprint", "ri_proc_start_abstime",
            "ri_proc_exit_abstime")]


#: More group members than this are not summed; a fork bomb is the timeout's job.
_MAX_GROUP_PIDS = 4096


def darwin_group_memory_bytes(pgid: int) -> int:
    """Physical footprint (as in Activity Monitor) of a process group.

    Returns 0 when nothing could be measured, e.g. the group is gone.
    """
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        list_pids = libproc.proc_listpgrppids
        pid_rusage = libproc.proc_pid_rusage
    except (OSError, AttributeError):
        return 0
    pids = (ctypes.c_int * _MAX_GROUP_PIDS)()
    count = list_pids(ctypes.c_int(pgid), pids, ctypes.c_int(ctypes.sizeof(pids)))
    total = 0
    for pid in pids[:max(count, 0)]:
        info = _RUsageInfoV0()
        # Non-zero means the process exited between the two calls.
        if pid > 0 and pid_rusage(ctypes.c_int(pid), ctypes.c_int(0),
                                  ctypes.byref(info)) == 0:
            total += info.ri_phys_footprint
    return total


class MemoryWatchdog:
    """Kill a process group once its total memory exceeds ``limit_mb``.

    Use as a context manager around waiting for the child; ``tripped`` says
    whether this watchdog did the killing.
    """

    def __init__(self, pgid: int, limit_mb: float, kill: Callable[[int], None]):
        self._pgid = pgid
        self._limit_bytes = int(limit_mb * 1024 * 1024)
        self._kill = kill
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._watch, name="sandbox-memory-watchdog", daemon=True)
        self.tripped = False

    def __enter__(self) -> "MemoryWatchdog":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join()

    def _watch(self) -> None:
        while not self._stop.is_set():
            if darwin_group_memory_bytes(self._pgid) > self._limit_bytes:
                self.tripped = True
                self._kill(self._pgid)
                return
            self._stop.wait(MEMORY_POLL_INTERVAL_S)


def make_preexec(limits: ResourceLimits):
    """Build the child-side ``preexec_fn``: new session + rlimits.

    Raises ``ResourceLimitUnsupportedError`` on platforms without
    ``resource``/``setsid``.
    """
    limits.validate()
    cpu_s = limits.cpu_s
    mem_bytes = None
    if limits.memory_mb is not None and not limits.needs_memory_watchdog:
        mem_bytes = int(limits.memory_mb * 1024 * 1024)

    def _preexec() -> None:
        # New session => new process group (replaces start_new_session=True;
        # CPython forbids combining it with a custom preexec_fn).
        os.setsid()
        if cpu_s is not None:
            # Soft limit first: deterministic SIGXCPU, detectable by the
            # parent. The hard limit follows after a short grace period.
            _resource.setrlimit(_resource.RLIMIT_CPU,
                                (int(cpu_s), int(cpu_s + CPU_HARD_GRACE_S)))
        if mem_bytes is not None:
            _resource.setrlimit(_resource.RLIMIT_AS, (mem_bytes, mem_bytes))

    return _preexec


def classify_resource_kill(returncode: int | None, stderr: str,
                           timed_out: bool) -> str | None:
    """Best-effort classification of a resource-limit kill.

    Returns ``"cpu"`` / ``"memory"`` / ``None``. ``timed_out`` kills are
    the runner's own timeout path, never a resource kill.
    """
    if timed_out or returncode is None:
        return None
    if returncode == -signal.SIGXCPU:
        return "cpu"
    if "MemoryError" in (stderr or ""):
        return "memory"
    return None
