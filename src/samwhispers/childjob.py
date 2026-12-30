"""Tie child processes to the lifetime of this process (Windows job object).

Without this, killing the supervisor leaves the worker and whisper-server
running invisibly, still listening for the hotkey. Only children are placed in
the job, never this process, so a relaunched supervisor or an opened browser is
unaffected. On other platforms this is a no-op.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
from typing import Any

log = logging.getLogger("samwhispers")

_lock = threading.Lock()
_job: int | None = None  # kept open for the life of the process, on purpose


def _create_job() -> int:
    import ctypes
    from ctypes import wintypes

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", ctypes.c_ulonglong * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    k32 = _kernel32()
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(f"CreateJobObject failed ({ctypes.get_last_error()})")
    info = _ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    # 9 = JobObjectExtendedLimitInformation
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise OSError(f"SetInformationJobObject failed ({ctypes.get_last_error()})")
    return int(job)


def _kernel32() -> Any:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    return k32


def tie_to_parent(proc: subprocess.Popen[Any]) -> None:
    """Make Windows end ``proc`` when this process ends, however it ends."""
    if sys.platform != "win32":
        return
    global _job
    try:
        import ctypes

        with _lock:
            if _job is None:
                _job = _create_job()
        handle = int(proc._handle)  # type: ignore[attr-defined]
        if not _kernel32().AssignProcessToJobObject(_job, handle):
            raise OSError(f"AssignProcessToJobObject failed ({ctypes.get_last_error()})")
    except Exception:
        log.debug("Could not tie child process to this one", exc_info=True)
