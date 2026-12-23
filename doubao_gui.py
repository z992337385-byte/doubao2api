"""doubao2api — Lightweight native Win32 system-tray launcher (no .NET / no WebView2).

Features:
  - Top-level crash excepthook installed before heavy imports: logs tracebacks to
    logs/crash.log and displays a Win32 MessageBoxW when running under pythonw.exe
  - Windows Job Object (KILL_ON_JOB_CLOSE | BREAKAWAY_OK) so Playwright/Camoufox
    children never outlive the launcher or lock data/browser_profile/parent.lock,
    while user browser windows break away cleanly
  - OS-level single-instance mutex (Local\\Doubao2API_SingleInstance_<port>) +
    proxy-bypass local IPC with IPv6 bracket formatting + in-process worker restart
  - Per-Monitor V2 HiDPI awareness, SM_CXSMICON/SM_CYSMICON icon loading,
    UI-thread-marshaled tray notifications, graceful shutdown on WM_ENDSESSION /
    SetConsoleCtrlHandler, and immediate uvicorn startup failure detection
"""

from __future__ import annotations

import argparse
import collections
import ctypes
from ctypes import wintypes
import datetime as _dt
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from typing import Callable
import urllib.request
import webbrowser

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]

HERE = os.path.dirname(os.path.abspath(__file__))
CRASH_LOG_PATH = os.path.join(HERE, "logs", "crash.log")
_CRASH_LOG_MAX_BYTES = 2 * 1024 * 1024

# Detect windowless launch (pythonw.exe) BEFORE redirecting None std streams.
_IS_NO_CONSOLE = (
    (sys.stdout is None and sys.stderr is None)
    or os.path.basename(sys.executable).lower() == "pythonw.exe"
)

MB_OK = 0x00000000
MB_ICONERROR = 0x00000010
MB_ICONWARNING = 0x00000030


def _show_message_box(title: str, text: str, flags: int = MB_OK | MB_ICONERROR) -> None:
    """Display a Win32 MessageBoxW safely even before full Win32 bindings load."""
    if sys.platform != "win32":
        return
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
        u32.MessageBoxW.restype = ctypes.c_int
        u32.MessageBoxW(None, str(text), str(title), int(flags))
    except Exception:
        pass


def _append_crash_log(detail: str) -> str:
    """Append crash diagnostics to logs/crash.log (best effort, never raises)."""
    try:
        os.makedirs(os.path.dirname(CRASH_LOG_PATH), exist_ok=True)
        try:
            if os.path.isfile(CRASH_LOG_PATH) and os.path.getsize(CRASH_LOG_PATH) > _CRASH_LOG_MAX_BYTES:
                bak = CRASH_LOG_PATH + ".1"
                if os.path.isfile(bak):
                    os.remove(bak)
                os.replace(CRASH_LOG_PATH, bak)
        except OSError:
            pass
        stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        header = (
            f"=== Doubao2API Crash [{stamp}] pid={os.getpid()} "
            f"python={sys.version.split()[0]} exe={sys.executable} ===\n"
        )
        with open(CRASH_LOG_PATH, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(header)
            fh.write(detail.rstrip() + "\n\n")
    except Exception:
        pass
    return CRASH_LOG_PATH


_ORIGINAL_EXCEPTHOOK = sys.excepthook
_ORIGINAL_THREAD_EXCEPTHOOK = getattr(threading, "excepthook", None)


def _crash_excepthook(exc_type, exc_value, exc_tb) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        _ORIGINAL_EXCEPTHOOK(exc_type, exc_value, exc_tb)
        return
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    _append_crash_log(tb_text)
    if _IS_NO_CONSOLE:
        _show_message_box(
            "Doubao2API — 启动或运行异常",
            (
                "Doubao2API 发生未捕获异常并已退出：\n\n"
                f"{exc_type.__name__}: {exc_value}\n\n"
                f"详细崩溃日志已写入：\n{CRASH_LOG_PATH}"
            ),
            MB_OK | MB_ICONERROR,
        )
    else:
        _ORIGINAL_EXCEPTHOOK(exc_type, exc_value, exc_tb)


def _thread_crash_excepthook(args) -> None:
    if issubclass(args.exc_type, (KeyboardInterrupt, SystemExit)):
        return
    tb_text = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
    thread_name = getattr(args.thread, "name", "unknown")
    _append_crash_log(f"[thread={thread_name}]\n{tb_text}")
    if not _IS_NO_CONSOLE and _ORIGINAL_THREAD_EXCEPTHOOK is not None:
        _ORIGINAL_THREAD_EXCEPTHOOK(args)


sys.excepthook = _crash_excepthook
if hasattr(threading, "excepthook"):
    threading.excepthook = _thread_crash_excepthook

# Prevent numpy/OpenBLAS (imported transitively by camoufox/browserforge) from
# pre-committing ~500 MB of unused multi-thread BLAS buffers on multi-core CPUs.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _enable_dpi_awareness() -> None:
    """Enable Per-Monitor V2 DPI awareness before creating windows or dialogs."""
    if sys.platform != "win32":
        return
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        if hasattr(u32, "SetProcessDpiAwarenessContext"):
            u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            u32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
            if u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        if shcore.SetProcessDpiAwareness(2) == 0:
            return
    except Exception:
        pass
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.SetProcessDPIAware.argtypes = []
        u32.SetProcessDPIAware.restype = wintypes.BOOL
        u32.SetProcessDPIAware()
    except Exception:
        pass


_enable_dpi_awareness()

APP_UMID = "Doubao2API.Desktop.Console"
if sys.platform == "win32":
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_UMID)
    except Exception:
        pass

ICON_PATH = os.path.join(HERE, "assets", "doubao2api.ico")
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_NAME = "Doubao2API"

# Heavy project imports happen AFTER crash hook + DPI awareness are installed.
import app_config
import doubao_server
from telemetry import logs


# --------------------------------------------------------------------------
# Host / URL / Direct Local HTTP Helpers (Bypass System Proxy + IPv6 Safe)

_DIRECT_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _parse_listen(listen: str) -> tuple[str, int]:
    """Parse host:port including bracketed or unbracketed IPv6 literals."""
    raw = (listen or "").strip()
    h, sep, p = raw.rpartition(":")
    if not sep:
        raise ValueError(f"无效的 --listen 参数: {listen!r}")
    host = h.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return (host or "127.0.0.1"), int(p)


def _resolve_connect_host(host: str) -> str:
    h = (host or "").strip()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if not h or h in ("0.0.0.0", "*"):
        return "127.0.0.1"
    if h == "::":
        return "::1"
    return h


def _format_host_for_url(host: str) -> str:
    h = _resolve_connect_host(host)
    if ":" in h and not (h.startswith("[") and h.endswith("]")):
        return f"[{h}]"
    return h


def _build_local_url(host: str, port: int, path: str = "/") -> str:
    suffix = path if path.startswith("/") else "/" + path
    return f"http://{_format_host_for_url(host)}:{port}{suffix}"


# --------------------------------------------------------------------------
# Windows Autostart Registry (HKCU\...\Run)


def _pythonw_exe() -> str:
    py_dir = os.path.dirname(sys.executable)
    candidate = os.path.join(py_dir, "pythonw.exe")
    return candidate if os.path.isfile(candidate) else sys.executable


def _autostart_command() -> str:
    script = os.path.join(HERE, "doubao_gui.py")
    return '"%s" "%s" --minimized' % (_pythonw_exe(), script)


def _normalize_path(path: str) -> str:
    cleaned = (path or "").strip().strip('"').strip("'")
    if not cleaned:
        return ""
    try:
        return os.path.normcase(os.path.realpath(os.path.abspath(cleaned)))
    except OSError:
        return os.path.normcase(os.path.normpath(os.path.abspath(cleaned)))


def _extract_autostart_script_path(cmd: str) -> str | None:
    text = (cmd or "").strip()
    if not text:
        return None
    try:
        parts = shlex.split(text, posix=False)
    except ValueError:
        parts = text.split()
    for raw in parts:
        token = raw.strip().strip('"').strip("'")
        if os.path.basename(token).lower() == "doubao_gui.py":
            return token
    return None


def is_autostart_enabled() -> bool:
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_REG_NAME)
    except OSError:
        return False
    script_path = _extract_autostart_script_path(str(val or ""))
    if not script_path:
        return False
    expected_script = os.path.join(HERE, "doubao_gui.py")
    return _normalize_path(script_path) == _normalize_path(expected_script)


def set_autostart(enable: bool) -> bool:
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enable:
                winreg.SetValueEx(key, RUN_REG_NAME, 0, winreg.REG_SZ, _autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, RUN_REG_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError as exc:
        logs.warn("server", "修改开机自启动注册表失败: %s" % exc)
        return False


# --------------------------------------------------------------------------
# Browser Launch Helper (Prefer Chrome Tab, Breakaway from Job Object)

CREATE_BREAKAWAY_FROM_JOB = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)


def _find_chrome_exe() -> str | None:
    candidates = [
        os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return shutil.which("chrome") or shutil.which("chrome.exe")


def open_in_browser(url: str) -> None:
    chrome = _find_chrome_exe()
    if chrome:
        popen_kwargs: dict[str, object] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = CREATE_BREAKAWAY_FROM_JOB
        try:
            subprocess.Popen([chrome, url], **popen_kwargs)
            return
        except OSError:
            # An outer parent Job Object may forbid breakaway; retry normally.
            popen_kwargs.pop("creationflags", None)
            try:
                subprocess.Popen([chrome, url], **popen_kwargs)
                return
            except Exception:
                pass
        except Exception:
            pass
    try:
        webbrowser.open(url)
    except Exception as exc:
        logs.warn("server", "打开浏览器失败: %s" % exc)


# --------------------------------------------------------------------------
# HTTP Readiness & Single-Instance Probe (Proxy-Bypass)


def _wait_http_ready(
    host: str,
    port: int,
    timeout: float = 12.0,
    server_thread: threading.Thread | None = None,
) -> bool:
    connect_host = _resolve_connect_host(host)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server_thread is not None and not server_thread.is_alive():
            return False
        try:
            with socket.create_connection((connect_host, port), timeout=0.4):
                return True
        except OSError:
            if server_thread is not None and not server_thread.is_alive():
                return False
            time.sleep(0.1)
    return False


def _probe_existing_instance(host: str, port: int, *, check_port: bool = True) -> str:
    """Return 'free', 'woken' (existing tray opened console), 'console' (CLI server), or 'legacy'."""
    if check_port and doubao_server.check_port_available(host, port):
        return "free"

    base = _build_local_url(host, port, "").rstrip("/")
    is_doubao = False

    # Prefer /healthz (works even if admin_password or LAN host is set), fallback to /api/admin/overview.
    try:
        with _DIRECT_HTTP_OPENER.open(base + "/healthz", timeout=1.5) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(payload, dict) and "ready" in payload and "version" in payload:
                    is_doubao = True
    except Exception:
        pass

    if not is_doubao:
        try:
            with _DIRECT_HTTP_OPENER.open(base + "/api/admin/overview", timeout=1.5) as resp:
                if resp.status == 200:
                    is_doubao = True
        except Exception:
            pass

    if not is_doubao:
        return "legacy"

    try:
        req = urllib.request.Request(
            base + "/api/admin/window/show",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _DIRECT_HTTP_OPENER.open(req, timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(payload, dict) and payload.get("shown"):
                return "woken"
    except Exception:
        pass
    return "console"


def _wake_existing_mutex_owner(host: str, port: int, timeout: float = 3.0) -> str:
    """Retry waking an existing tray instance that holds the single-instance mutex."""
    deadline = time.monotonic() + timeout
    while True:
        probe = _probe_existing_instance(host, port, check_port=False)
        if probe in ("woken", "console"):
            return probe
        if time.monotonic() >= deadline:
            return "starting"
        time.sleep(0.25)


# --------------------------------------------------------------------------
# Pure Win32 System Tray, Job Object, Mutex & Console Ctrl Handler


LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_COMMAND = 0x0111
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
WM_TRAY_NOTIFY = WM_APP + 2
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B

CTRL_C_EVENT = 0
CTRL_BREAK_EVENT = 1
CTRL_CLOSE_EVENT = 2
CTRL_LOGOFF_EVENT = 5
CTRL_SHUTDOWN_EVENT = 6

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001
NIIF_WARNING = 0x00000002
NIIF_ERROR = 0x00000003

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512
SM_CXSMICON = 49
SM_CYSMICON = 50

MF_STRING = 0x00000000
MF_CHECKED = 0x00000008
MF_UNCHECKED = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RIGHTALIGN = 0x0008
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

ERROR_ALREADY_EXISTS = 183
JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

ID_MENU_OPEN = 1001
ID_MENU_RESTART_WORKER = 1002
ID_MENU_AUTOSTART = 1003
ID_MENU_EXIT = 1004


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)

_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

_kernel32.GetCurrentProcess.argtypes = []
_kernel32.GetCurrentProcess.restype = wintypes.HANDLE

_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL

_kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE

_kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
]
_kernel32.SetInformationJobObject.restype = wintypes.BOOL

_kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

_kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateMutexW.restype = wintypes.HANDLE

_kernel32.SetConsoleCtrlHandler.argtypes = [PHANDLER_ROUTINE, wintypes.BOOL]
_kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL

_kernel32.GetConsoleWindow.argtypes = []
_kernel32.GetConsoleWindow.restype = wintypes.HWND

_user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
_user32.RegisterWindowMessageW.restype = wintypes.UINT

_user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
_user32.RegisterClassExW.restype = wintypes.ATOM

_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
_user32.CreateWindowExW.restype = wintypes.HWND

_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.DefWindowProcW.restype = LRESULT

_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL

_user32.PostQuitMessage.argtypes = [ctypes.c_int]
_user32.PostQuitMessage.restype = None

_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.PostMessageW.restype = wintypes.BOOL

_user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_user32.GetMessageW.restype = wintypes.BOOL

_user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.TranslateMessage.restype = wintypes.BOOL

_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.DispatchMessageW.restype = LRESULT

_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int

_user32.LoadImageW.argtypes = [
    wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
_user32.LoadImageW.restype = wintypes.HANDLE

_user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
_user32.LoadIconW.restype = wintypes.HICON

_user32.DestroyIcon.argtypes = [wintypes.HICON]
_user32.DestroyIcon.restype = wintypes.BOOL

_user32.CreatePopupMenu.argtypes = []
_user32.CreatePopupMenu.restype = wintypes.HMENU

_user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
_user32.AppendMenuW.restype = wintypes.BOOL

_user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
_user32.SetMenuDefaultItem.restype = wintypes.BOOL

_user32.TrackPopupMenuEx.argtypes = [
    wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
]
_user32.TrackPopupMenuEx.restype = wintypes.BOOL

_user32.DestroyMenu.argtypes = [wintypes.HMENU]
_user32.DestroyMenu.restype = wintypes.BOOL

_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL

_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL

_user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
_user32.MessageBoxW.restype = ctypes.c_int

_shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
_shell32.Shell_NotifyIconW.restype = wintypes.BOOL


_job_handle: int | None = None


def _setup_process_job_object() -> int | None:
    """Create a Windows Job Object with KILL_ON_JOB_CLOSE | BREAKAWAY_OK and
    assign the current process so child node.exe / camoufox.exe never leak."""
    global _job_handle
    if sys.platform != "win32":
        return None
    if _job_handle:
        return _job_handle
    hjob = _kernel32.CreateJobObjectW(None, None)
    if not hjob:
        logs.warn("server", "创建 Windows Job Object 失败 (err=%d)" % ctypes.get_last_error())
        return None
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = (
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK
    )
    if not _kernel32.SetInformationJobObject(
        hjob,
        JobObjectExtendedLimitInformation,
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        err = ctypes.get_last_error()
        _kernel32.CloseHandle(hjob)
        logs.warn("server", "设置 Windows Job Object 限制失败 (err=%d)" % err)
        return None
    if not _kernel32.AssignProcessToJobObject(hjob, _kernel32.GetCurrentProcess()):
        err = ctypes.get_last_error()
        _kernel32.CloseHandle(hjob)
        logs.warn("server", "绑定进程到 Windows Job Object 失败 (err=%d)" % err)
        return None
    _job_handle = hjob
    return hjob


def _acquire_single_instance_mutex(port: int) -> tuple[int | None, bool]:
    """Acquire Local\\Doubao2API_SingleInstance_<port>. Returns (handle, already_exists)."""
    if sys.platform != "win32":
        return None, False
    mutex_name = f"Local\\Doubao2API_SingleInstance_{port}"
    ctypes.set_last_error(0)
    hmutex = _kernel32.CreateMutexW(None, False, mutex_name)
    err = ctypes.get_last_error()
    if not hmutex:
        logs.warn("server", "创建单实例互斥锁失败 (err=%d)" % err)
        return None, False
    return hmutex, (err == ERROR_ALREADY_EXISTS)


def _release_handle(handle: int | None) -> None:
    if handle and sys.platform == "win32":
        try:
            _kernel32.CloseHandle(handle)
        except Exception:
            pass


class NativeTrayApp:
    """Minimal native Win32 notification icon with thread-safe notifications & HiDPI support."""

    def __init__(
        self,
        url: str,
        icon_path: str,
        show_balloon: bool = True,
        on_end_session: Callable[[], None] | None = None,
    ) -> None:
        self.url = url
        self.icon_path = icon_path
        self.show_balloon = show_balloon
        self._on_end_session = on_end_session
        self.hinst = _kernel32.GetModuleHandleW(None)
        self.hwnd: int | None = None
        self.hicon: int | None = None
        self._owns_icon = False
        self._tray_added = False
        self._state_lock = threading.Lock()
        self._last_open_at = 0.0
        self._notify_queue: collections.deque[tuple[str, str, int]] = collections.deque(maxlen=16)
        self._wm_taskbar_created = _user32.RegisterWindowMessageW("TaskbarCreated")
        self._wndproc = WNDPROC(self._on_message)

    def open_console(self) -> None:
        now = time.monotonic()
        with self._state_lock:
            if now - self._last_open_at < 1.0:
                return
            self._last_open_at = now
        threading.Thread(target=open_in_browser, args=(self.url,), name="tray-open-browser", daemon=True).start()

    def request_exit(self) -> None:
        with self._state_lock:
            hwnd = self.hwnd
        if hwnd:
            _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)

    def _restart_worker(self) -> None:
        def _do() -> None:
            try:
                res = doubao_server.restart_worker_async()
                if isinstance(res, tuple):
                    ok = bool(res[0]) if len(res) > 0 else False
                    detail = str(res[1]) if len(res) > 1 and res[1] else ""
                    if not ok:
                        msg = detail or "浏览器正在启动或重启中，请稍候再试。"
                        self._notify("Doubao2API", msg, NIIF_WARNING)
                        return
                elif res is False or (isinstance(res, dict) and res.get("ok") is False):
                    detail = res.get("detail") if isinstance(res, dict) else None
                    msg = str(detail) if detail else "浏览器正在启动或重启中，请稍候再试。"
                    self._notify("Doubao2API", msg, NIIF_WARNING)
                    return
                self._notify("Doubao2API", "已触发重启内置浏览器（按需 1 页保活）", NIIF_INFO)
            except Exception as exc:
                logs.warn("server", "托盘重启浏览器失败: %s" % exc)
                detail = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
                self._notify("Doubao2API — 重启失败", f"重启内置浏览器失败：{detail}", NIIF_ERROR)

        threading.Thread(target=_do, name="tray-restart-worker", daemon=True).start()

    def _load_icon(self) -> None:
        cx = _user32.GetSystemMetrics(SM_CXSMICON) or 16
        cy = _user32.GetSystemMetrics(SM_CYSMICON) or 16
        if self.icon_path and os.path.isfile(self.icon_path):
            h = _user32.LoadImageW(
                None, self.icon_path, IMAGE_ICON, cx, cy, LR_LOADFROMFILE
            )
            if not h:
                h = _user32.LoadImageW(
                    None, self.icon_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE
                )
            if h:
                self.hicon = h
                self._owns_icon = True
                return
        self.hicon = _user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
        self._owns_icon = False

    def _make_nid(
        self,
        flags: int,
        tip: str = "",
        info_title: str = "",
        info_text: str = "",
        info_flags: int = NIIF_INFO,
    ) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self.hicon
        if tip:
            nid.szTip = tip[:127]
        if info_title:
            nid.szInfoTitle = info_title[:63]
        if info_text:
            nid.szInfo = info_text[:255]
            nid.dwInfoFlags = info_flags
            nid.uTimeoutOrVersion = 2500
        return nid

    def _add_tray_icon(self, balloon: bool = False) -> bool:
        if not self.hwnd:
            return False
        flags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        title = ""
        text = ""
        if balloon:
            flags |= NIF_INFO
            title = "Doubao2API 已在后台运行（轻量模式）"
            text = "左键点击托盘图标在 Chrome 打开控制台，右键可重启或退出。"
        nid = self._make_nid(flags, tip="Doubao2API (左键打开控制台)", info_title=title, info_text=text)
        if _shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            self._tray_added = True
            return True
        return False

    def _notify(self, title: str, text: str, info_flags: int = NIIF_INFO) -> None:
        """Thread-safe balloon notification marshaled onto the UI message loop."""
        with self._state_lock:
            hwnd = self.hwnd
            if not hwnd:
                return
            self._notify_queue.append((title, text, info_flags))
        _user32.PostMessageW(hwnd, WM_TRAY_NOTIFY, 0, 0)

    def _drain_notifications(self) -> None:
        """Execute queued Shell_NotifyIconW updates strictly on the UI thread."""
        with self._state_lock:
            pending = list(self._notify_queue)
            self._notify_queue.clear()
        if not self.hwnd or not self._tray_added:
            return
        for title, text, info_flags in pending:
            nid = self._make_nid(
                NIF_INFO,
                info_title=title,
                info_text=text,
                info_flags=info_flags,
            )
            _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _remove_tray_icon(self) -> None:
        if self.hwnd and self._tray_added:
            nid = self._make_nid(0)
            _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            self._tray_added = False

    def _show_context_menu(self) -> None:
        hmenu = _user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            _user32.AppendMenuW(hmenu, MF_STRING, ID_MENU_OPEN, "打开控制台 (Chrome)")
            _user32.SetMenuDefaultItem(hmenu, ID_MENU_OPEN, 0)
            _user32.AppendMenuW(hmenu, MF_STRING, ID_MENU_RESTART_WORKER, "重启浏览器内核")
            _user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            auto_flags = MF_STRING | (MF_CHECKED if is_autostart_enabled() else MF_UNCHECKED)
            _user32.AppendMenuW(hmenu, auto_flags, ID_MENU_AUTOSTART, "开机自启动")
            _user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            _user32.AppendMenuW(hmenu, MF_STRING, ID_MENU_EXIT, "退出 Doubao2API")

            pt = wintypes.POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            _user32.SetForegroundWindow(self.hwnd)
            cmd = _user32.TrackPopupMenuEx(
                hmenu,
                TPM_RIGHTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                pt.x,
                pt.y,
                self.hwnd,
                None,
            )
            _user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
            if cmd == ID_MENU_OPEN:
                self.open_console()
            elif cmd == ID_MENU_RESTART_WORKER:
                self._restart_worker()
            elif cmd == ID_MENU_AUTOSTART:
                set_autostart(not is_autostart_enabled())
            elif cmd == ID_MENU_EXIT:
                _user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        finally:
            _user32.DestroyMenu(hmenu)

    def _on_message(self, hwnd, msg, wparam, lparam):
        if msg == self._wm_taskbar_created and self._wm_taskbar_created:
            self._tray_added = False
            self._add_tray_icon(balloon=False)
            return 0
        if msg == WM_TRAY_NOTIFY:
            self._drain_notifications()
            return 0
        if msg == WM_TRAYICON:
            ev = lparam & 0xFFFF
            if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self.open_console()
                return 0
            if ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_context_menu()
                return 0
        elif msg == WM_QUERYENDSESSION:
            logs.info("server", "收到系统关机/注销询问 (WM_QUERYENDSESSION)，准备有序退出")
            return 1
        elif msg == WM_ENDSESSION:
            if wparam:
                logs.info("server", "收到系统关机/注销事件 (WM_ENDSESSION)，执行优雅停机")
                self._remove_tray_icon()
                if self._on_end_session is not None:
                    try:
                        self._on_end_session()
                    except Exception:
                        pass
                _user32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_CLOSE:
            self._remove_tray_icon()
            _user32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_DESTROY:
            self._remove_tray_icon()
            with self._state_lock:
                self.hwnd = None
                self._notify_queue.clear()
            _user32.PostQuitMessage(0)
            return 0
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self) -> None:
        self._load_icon()
        cls_name = "Doubao2APINativeTrayClass_%d" % os.getpid()
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = self.hinst
        wc.hIcon = self.hicon
        wc.hIconSm = self.hicon
        wc.lpszClassName = cls_name
        if not _user32.RegisterClassExW(ctypes.byref(wc)):
            raise OSError("RegisterClassExW failed: %d" % ctypes.get_last_error())

        hwnd = _user32.CreateWindowExW(
            0, cls_name, "Doubao2API Tray", 0,
            0, 0, 0, 0,
            None, None, self.hinst, None,
        )
        if not hwnd:
            raise OSError("CreateWindowExW failed: %d" % ctypes.get_last_error())
        with self._state_lock:
            self.hwnd = hwnd

        added = False
        for _ in range(5):
            if self._add_tray_icon(balloon=self.show_balloon):
                added = True
                break
            time.sleep(0.4)
        if not added:
            _user32.DestroyWindow(hwnd)
            raise OSError("Shell_NotifyIconW(NIM_ADD) failed: %d" % ctypes.get_last_error())

        doubao_server.set_show_window_callback(self.open_console)
        try:
            msg = wintypes.MSG()
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            doubao_server.set_show_window_callback(None)
            self._remove_tray_icon()
            with self._state_lock:
                self.hwnd = None
                self._notify_queue.clear()
            if self._owns_icon and self.hicon:
                _user32.DestroyIcon(self.hicon)
                self.hicon = None


# --------------------------------------------------------------------------
# Entrypoint


def main() -> int:
    ap = argparse.ArgumentParser(description="Doubao2API Lightweight Tray Service")
    ap.add_argument("--listen", default=None, help="override host:port from config.json")
    ap.add_argument("--session", default=app_config.SESSION_PATH)
    ap.add_argument("--refresh-session", action="store_true")
    ap.add_argument("--show-browser", action="store_true",
                    help="show the underlying Camoufox window for debugging")
    ap.add_argument("--no-worker", action="store_true",
                    help="open console without auto-starting Camoufox")
    ap.add_argument("--minimized", action="store_true",
                    help="start silently in the system tray without opening a browser tab")
    ap.add_argument("--cli", action="store_true",
                    help="run in console mode without a system tray icon")
    args = ap.parse_args()

    cfg = app_config.load()
    if args.listen:
        host, port_num = _parse_listen(args.listen)
    else:
        host = str(cfg["host"]).strip()
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        port_num = int(cfg["port"])

    connect_host = _resolve_connect_host(host)
    url = _build_local_url(host, port_num, "/")

    # 1. OS-level single-instance mutex eliminates concurrent double-launch TOCTOU races.
    hmutex, already_exists = _acquire_single_instance_mutex(port_num)
    if already_exists:
        _release_handle(hmutex)
        woke = _wake_existing_mutex_owner(host, port_num, timeout=3.0)
        if woke == "console":
            open_in_browser(url)
        return 0

    # 2. Check for existing non-tray instance or port conflict before starting runtime.
    probe = _probe_existing_instance(host, port_num)
    if probe == "woken":
        _release_handle(hmutex)
        return 0
    if probe == "console":
        _release_handle(hmutex)
        open_in_browser(url)
        return 0
    if probe == "legacy":
        _release_handle(hmutex)
        _show_message_box(
            "Doubao2API — 端口占用提示",
            "检测到本机 %s:%d 已被其他进程占用。\n请先关闭占用的进程或修改端口后再启动。"
            % (_format_host_for_url(host), port_num),
            MB_OK | MB_ICONWARNING,
        )
        return 2

    # 3. Bind current process to a Windows Job Object before spawning worker subprocesses.
    _setup_process_job_object()

    uvi_server = None
    server_thread: threading.Thread | None = None
    server_error: list[str] = []
    tray_ref: list[NativeTrayApp | None] = [None]
    stop_event = threading.Event()
    shutdown_lock = threading.Lock()
    shutdown_done = False
    console_handler = None

    def _shutdown_once() -> None:
        nonlocal shutdown_done
        with shutdown_lock:
            if shutdown_done:
                return
            shutdown_done = True
        stop_event.set()
        try:
            logs.close()
        except Exception:
            pass
        if uvi_server is not None:
            try:
                uvi_server.should_exit = True
            except Exception:
                pass
        if server_thread is not None and server_thread.is_alive():
            server_thread.join(timeout=4.0)
            if server_thread.is_alive() and uvi_server is not None:
                try:
                    uvi_server.force_exit = True
                except Exception:
                    pass
                server_thread.join(timeout=1.5)
        try:
            doubao_server.shutdown_runtime()
        except Exception as exc:
            _append_crash_log(f"shutdown_runtime exception: {exc}")

    # Register Windows console control handler in CLI / console-attached modes.
    if sys.platform == "win32" and (args.cli or not _IS_NO_CONSOLE):
        def _on_console_ctrl(ctrl_type: int) -> bool:
            if ctrl_type in (
                CTRL_C_EVENT,
                CTRL_BREAK_EVENT,
                CTRL_CLOSE_EVENT,
                CTRL_LOGOFF_EVENT,
                CTRL_SHUTDOWN_EVENT,
            ):
                stop_event.set()
                tray = tray_ref[0]
                if tray is not None:
                    tray.request_exit()
                if ctrl_type in (CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT):
                    _shutdown_once()
                return True
            return False

        console_handler = PHANDLER_ROUTINE(_on_console_ctrl)
        if not _kernel32.SetConsoleCtrlHandler(console_handler, True):
            console_handler = None

    try:
        headless_override = False if args.show_browser else None
        doubao_server.prepare_runtime(
            listen="%s:%d" % (_format_host_for_url(host) if ":" in host else host, port_num),
            session_path=args.session,
            headless_override=headless_override,
            refresh_session=args.refresh_session,
            auto_start_worker=not args.no_worker,
        )

        import uvicorn

        uvi_cfg = uvicorn.Config(
            doubao_server.app,
            host=host,
            port=port_num,
            log_level="warning",
            access_log=False,
        )
        uvi_server = uvicorn.Server(uvi_cfg)

        def _run_uvicorn() -> None:
            try:
                uvi_server.run()
            except SystemExit as exc:
                if exc.code not in (None, 0):
                    server_error.append(f"uvicorn 异常退出 (exit={exc.code})")
            except BaseException as exc:
                server_error.append(f"{type(exc).__name__}: {exc}")

        server_thread = threading.Thread(
            target=_run_uvicorn, name="uvicorn-tray", daemon=True
        )
        server_thread.start()

        if not _wait_http_ready(host, port_num, timeout=12.0, server_thread=server_thread):
            if not server_thread.is_alive():
                reason = (
                    server_error[0]
                    if server_error
                    else f"本地 HTTP 服务 ({connect_host}:{port_num}) 启动失败并已提前退出。"
                )
                logs.error("server", "uvicorn 启动失败: %s" % reason)
                _append_crash_log(f"uvicorn startup failed ({host}:{port_num}): {reason}")
                if _IS_NO_CONSOLE or not args.cli:
                    _show_message_box(
                        "Doubao2API — 启动失败",
                        (
                            "本地 HTTP 服务启动失败，程序已退出：\n\n"
                            f"{reason}\n"
                            f"监听地址：{host}:{port_num}\n\n"
                            "请检查端口占用、监听配置或查看 logs/doubao2api.log。"
                        ),
                        MB_OK | MB_ICONERROR,
                    )
                return 1
            logs.warn("server", "本地 HTTP 服务在 12 秒内未就绪，请检查端口或日志 -> %s" % url)
        else:
            logs.info("server", "轻量托盘服务已启动（无 WebView2/.NET 壳） -> %s" % url)

        if args.cli:
            logs.info("server", "运行在命令行模式（按 Ctrl+C 优雅退出） -> %s" % url)
            try:
                while server_thread.is_alive() and not stop_event.is_set():
                    stop_event.wait(timeout=0.5)
            except KeyboardInterrupt:
                pass
            return 0

        if not args.minimized:
            open_in_browser(url)

        try:
            tray = NativeTrayApp(
                url=url,
                icon_path=ICON_PATH,
                show_balloon=args.minimized,
                on_end_session=_shutdown_once,
            )
            tray_ref[0] = tray
            tray.run()
        except Exception as exc:
            tb_text = traceback.format_exc()
            logs.error("server", "系统托盘初始化失败，程序即将安全退出: %s" % exc)
            _append_crash_log(f"NativeTrayApp init/run failed:\n{tb_text}")
            if _IS_NO_CONSOLE:
                _show_message_box(
                    "Doubao2API — 托盘初始化失败",
                    (
                        "系统托盘图标初始化失败，Doubao2API 已安全退出（避免滞留无界面后台进程）：\n\n"
                        f"{type(exc).__name__}: {exc}\n\n"
                        f"详细日志已写入：{CRASH_LOG_PATH}\n"
                        "如需无托盘运行，请改用 start.cmd --cli。"
                    ),
                    MB_OK | MB_ICONERROR,
                )
            return 1
    finally:
        _shutdown_once()
        if console_handler is not None and sys.platform == "win32":
            try:
                _kernel32.SetConsoleCtrlHandler(console_handler, False)
            except Exception:
                pass
        _release_handle(hmutex)

    return 0


if __name__ == "__main__":
    sys.exit(main())
