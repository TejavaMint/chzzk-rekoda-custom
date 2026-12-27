"""Interpreter and console flags shared by GUI launchers and child processes."""

import errno
import os
import re
import subprocess
import sys
import unicodedata
from contextlib import contextmanager
from pathlib import Path


def console_python():
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonw.exe":
        return str(executable.with_name("python.exe"))
    return str(executable)


def hidden_process_kwargs():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


WINDOWS_ABOVE_NORMAL_PRIORITY_CLASS = getattr(
    subprocess, "ABOVE_NORMAL_PRIORITY_CLASS", 0x00008000
)


def above_normal_creationflags(base_flags: int = 0) -> int:
    if os.name != "nt":
        return 0
    return int(base_flags) | WINDOWS_ABOVE_NORMAL_PRIORITY_CLASS


def elevate_current_process_priority() -> bool:
    """Raise current process priority to AboveNormal on Windows (no-op elsewhere)."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetPriorityClass.restype = wintypes.BOOL
        handle = kernel32.GetCurrentProcess()
        return bool(
            kernel32.SetPriorityClass(handle, WINDOWS_ABOVE_NORMAL_PRIORITY_CLASS)
        )
    except Exception:
        return False


def read_pipe(fd, size):
    """Read a GUI pipe without CRT buffering or buffered-stdin shutdown locks."""
    if sys.platform != "win32":
        return os.read(fd, size)

    import _winapi
    import ctypes
    import msvcrt

    # QProcess opens the child's named-pipe handles with FILE_FLAG_OVERLAPPED.
    # A synchronous CRT read can report completion before data has arrived.
    try:
        operation, _ = _winapi.ReadFile(msvcrt.get_osfhandle(fd), size, overlapped=True)
        _, error = operation.GetOverlappedResult(True)
        if error not in (0, _winapi.ERROR_MORE_DATA):
            raise ctypes.WinError(error)
        return operation.getbuffer()
    except OSError as error:
        if getattr(error, "winerror", None) in (
            _winapi.ERROR_BROKEN_PIPE,
            _winapi.ERROR_NO_DATA,
        ):
            return b""
        raise


def write_pipe(fd, data):
    """Write a complete binary message, including partial or pending writes."""
    data = memoryview(data)
    while data:
        if sys.platform == "win32":
            import _winapi
            import ctypes
            import msvcrt

            operation, _ = _winapi.WriteFile(
                msvcrt.get_osfhandle(fd), data, overlapped=True
            )
            written, error = operation.GetOverlappedResult(True)
            if error:
                raise ctypes.WinError(error)
        else:
            written = os.write(fd, data)
        if not written:
            raise BrokenPipeError(errno.EPIPE, "pipe write returned zero bytes")
        data = data[written:]


@contextmanager
def terminal_display_mode():
    """Use Windows VT redraws instead of clearing each legacy-console line."""
    restore = None
    enabled = False
    if sys.platform == "win32" and sys.stdout and sys.stdout.isatty():
        try:
            import ctypes
            import msvcrt
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetConsoleMode.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel.GetConsoleMode.restype = wintypes.BOOL
            kernel.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.SetConsoleMode.restype = wintypes.BOOL
            handle = msvcrt.get_osfhandle(sys.stdout.fileno())
            mode = wintypes.DWORD()
            if kernel.GetConsoleMode(handle, ctypes.byref(mode)):
                enabled = bool(kernel.SetConsoleMode(handle, mode.value | 0x0004))
                if enabled:
                    restore = lambda: kernel.SetConsoleMode(handle, mode.value)
        except (AttributeError, OSError, ValueError):
            pass
    try:
        yield enabled
    finally:
        if restore:
            restore()


def sanitize_terminal_text(text: str, fallback: str = "") -> str:
    """Strip characters whose cell width diverges in legacy Windows consoles."""
    parts = []
    for ch in str(text or ""):
        code = ord(ch)
        if code == 0x2192:
            parts.append("->")
            continue
        if code == 0x00D7:
            parts.append("x")
            continue
        if code > 0xFFFF:
            continue
        if ch in "\r\n\t":
            parts.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat in {"Cc", "Cf", "Cs", "Co", "Cn", "Mn", "Mc", "Me", "So"}:
            continue
        if unicodedata.east_asian_width(ch) == "A":
            if ch in {"·", "・"}:
                parts.append(" ")
            elif ch in {"—", "–", "―", "─"}:
                parts.append("-")
            elif ch in {"‘", "’"}:
                parts.append("'")
            elif ch in {"“", "”"}:
                parts.append('"')
            elif ch == "…":
                parts.append("...")
            continue
        parts.append(ch)
    cleaned = re.sub(r"\s+", " ", "".join(parts)).strip()
    if cleaned:
        return cleaned
    if fallback:
        fb = sanitize_terminal_text(fallback, "")
        return fb or str(fallback)
    return ""
