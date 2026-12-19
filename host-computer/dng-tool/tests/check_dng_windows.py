"""Start the Windows GUI with only the files required by the single-EXE package."""
import ctypes
from ctypes import wintypes
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

user = ctypes.WinDLL("user32")
kernel = ctypes.WinDLL("kernel32")
callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user.EnumWindows.argtypes = [callback, wintypes.LPARAM]
user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]


def launch(exe):
    windows = []

    @callback
    def find(hwnd, _):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == process.pid:
            name = ctypes.create_unicode_buffer(80)
            user.GetClassNameW(hwnd, name, len(name))
            if name.value == "FilmkornDNG":
                windows.append(hwnd)
        return True

    # Loader failures must produce an exit status instead of a modal error in CI.
    previous = kernel.SetErrorMode(0x0001 | 0x0002)
    try:
        process = subprocess.Popen([exe], cwd=exe.parent)
    finally:
        kernel.SetErrorMode(previous)
    try:
        deadline = time.monotonic() + 30
        while not windows:
            if process.poll() is not None:
                raise RuntimeError(f"Standalone app exited before startup: 0x{process.returncode:08X}")
            if time.monotonic() >= deadline:
                raise TimeoutError("Standalone app did not create its main window")
            user.EnumWindows(find, 0)
            time.sleep(0.1)
        if not user.PostMessageW(windows[0], 0x0010, 0, 0):  # WM_CLOSE
            raise RuntimeError("Cannot close test window")
        if process.wait(timeout=10) != 0:
            raise RuntimeError("Standalone app did not close normally")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


if __name__ == "__main__":
    source = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory(dir=source.parent) as temp:
        exe = Path(shutil.copyfile(source, Path(temp) / source.name))
        try:
            launch(exe)
        finally:
            # On Windows ARM the emulated executable can remain mapped briefly
            # after wait() reports exit. Retry only removal of the test copy.
            deadline = time.monotonic() + 10
            while True:
                try:
                    exe.unlink()
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.2)
    print("Standalone Windows GUI launch and close passed")
