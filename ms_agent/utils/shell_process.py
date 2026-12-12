# Copyright (c) ModelScope Contributors. All rights reserved.
"""Own a shell's entire process tree for the lifetime of a tool call."""
import asyncio
import os
import signal
import subprocess
import sys


def _windows_job():
    """Keep descendants in a kill-on-close job, before starting the shell.

    The small Windows supervisor owns the only job handle. Killing it also
    closes that handle, including when a shell has already exited but left
    descendants behind. No PID enumeration or race with child creation is used.
    """
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ('ProcessTime', ctypes.c_int64), ('JobTime', ctypes.c_int64),
            ('Flags', wintypes.DWORD), ('MinWorkingSet', ctypes.c_size_t),
            ('MaxWorkingSet', ctypes.c_size_t),
            ('ActiveProcesses', wintypes.DWORD), ('Affinity', ctypes.c_size_t),
            ('Priority', wintypes.DWORD), ('Scheduling', wintypes.DWORD)
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64)
                    for name in ('ReadOps', 'WriteOps', 'OtherOps',
                                 'ReadBytes', 'WriteBytes', 'OtherBytes')]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [('Basic', BasicLimits), ('Io', IoCounters),
                    ('ProcessMemory', ctypes.c_size_t),
                    ('JobMemory', ctypes.c_size_t),
                    ('PeakProcessMemory', ctypes.c_size_t),
                    ('PeakJobMemory', ctypes.c_size_t)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
    ]
    kernel.AssignProcessToJobObject.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE
    ]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.Basic.Flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits),
                                           ctypes.sizeof(limits))
            or not kernel.AssignProcessToJobObject(
                job, kernel.GetCurrentProcess())):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(job)
        raise error
    return job


class ShellProcess:

    def __init__(self, process):
        self.process = process
        # A single reader survives cancellation/timeouts until close drains it.
        self._output = asyncio.create_task(process.communicate())

    @property
    def returncode(self):
        return self.process.returncode

    async def communicate(self):
        return await asyncio.shield(self._output)

    async def close(self):
        if os.name == 'nt':
            if self.process.returncode is None:
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass
        else:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        # Even repeated Stop requests must wait for process and pipe cleanup.
        cancelled = False
        while not self._output.done():
            try:
                await asyncio.shield(self._output)
            except asyncio.CancelledError:
                cancelled = True
        self._output.result()
        if cancelled:
            raise asyncio.CancelledError


async def start_shell(command, *, cwd, env):
    options = dict(
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env)
    if os.name == 'nt':
        spawn = asyncio.create_subprocess_exec(
            sys.executable,
            os.path.abspath(__file__),
            command,
            creationflags=subprocess.CREATE_NO_WINDOW,
            **options)
    else:
        spawn = asyncio.create_subprocess_shell(
            command, start_new_session=True, **options)
    pending = asyncio.create_task(spawn)
    try:
        return ShellProcess(await asyncio.shield(pending))
    except asyncio.CancelledError:
        # Cancellation during process creation must not orphan the new shell.
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                pass
        process = ShellProcess(pending.result())
        await process.close()
        raise


if __name__ == '__main__':
    # This supervisor is Windows-only; the handle is intentionally kept alive
    # until process exit. Closing it explicitly would also terminate ourselves.
    _job = _windows_job()
    sys.exit(subprocess.call(sys.argv[1], shell=True))
