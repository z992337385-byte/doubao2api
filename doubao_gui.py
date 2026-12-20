"""doubao2api — Lightweight native Win32 system-tray launcher (no .NET / no WebView2).

Features:
  - Pure ctypes Win32 system tray icon (assets/doubao2api.ico) using ~0 extra RAM
    compared to pywebview + pythonnet (.NET CLR + 6x msedgewebview2 processes)
  - Opens the admin console in Chrome (or default browser) as a normal tab;
    closing that tab leaves the API server & Camoufox running silently in tray
  - System tray menu:
      打开控制台 (Chrome) | 重启浏览器内核 | 开机自启动 | 退出 Doubao2API
  - Single-instance wakeup: launching again opens the console tab instead of
    failing on port conflict
  - Automatically restores the tray icon if explorer.exe restarts
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import winreg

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

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

APP_UMID = "Doubao2API.Desktop.Console"
try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_UMID)
except Exception:
    pass

ICON_PATH = os.path.join(HERE, "assets", "doubao2api.ico")
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_NAME = "Doubao2API"

import app_config
import doubao_server
from telemetry import logs


# --------------------------------------------------------------------------
# Windows Autostart Registry (HKCU\...\Run)


def _pythonw_exe() -> str:
    py_dir = os.path.dirname(sys.executable)
    candidate = os.path.join(py_dir, "pythonw.exe")
    return candidate if os.path.isfile(candidate) else sys.executable


def _autostart_command() -> str:
    script = os.path.join(HERE, "doubao_gui.py")
    return '"%s" "%s" --minimized' % (_pythonw_exe(), script)


def is_autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_REG_NAME)
            return bool(val and "doubao_gui.py" in str(val))
    except OSError:
        return False


def set_autostart(enable: bool) -> bool:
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
# Browser Launch Helper (Prefer Chrome Tab, Fallback to System Default)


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
        try:
            subprocess.Popen(
                [chrome, url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            return
        except Exception:
            pass
    try:
        webbrowser.open(url)
    except Exception as exc:
        logs.warn("server", "打开浏览器失败: %s" % exc)


# --------------------------------------------------------------------------
# HTTP Readiness & Single-Instance Probe


def _wait_http_ready(host: str, port: int, timeout: float = 12.0) -> bool:
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((connect_host, port), timeout=0.4):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _probe_existing_instance(host: str, port: int) -> str:
    """Return 'free', 'woken' (existing tray opened console), 'console' (CLI server), or 'legacy'."""
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    if doubao_server.check_port_available(host, port):
        return "free"
    base = "http://%s:%d" % (connect_host, port)
    try:
        with urllib.request.urlopen(base + "/api/admin/overview", timeout=1.5) as resp:
            if resp.status != 200:
                return "legacy"
    except Exception:
        return "legacy"

    try:
        req = urllib.request.Request(
            base + "/api/admin/window/show",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            if payload.get("shown"):
                return "woken"
    except Exception:
        pass
    return "console"


# --------------------------------------------------------------------------
# Pure Win32 System Tray (Zero .NET / Zero WebView2)


LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

MF_STRING = 0x00000000
MF_CHECKED = 0x00000008
MF_UNCHECKED = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RIGHTALIGN = 0x0008
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

MB_OK = 0x00000000
MB_ICONWARNING = 0x00000030

ID_MENU_OPEN = 1001
ID_MENU_RESTART_WORKER = 1002
ID_MENU_AUTOSTART = 1003
ID_MENU_EXIT = 1004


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


class NativeTrayApp:
    """Minimal native Win32 notification icon with context menu."""

    def __init__(self, url: str, icon_path: str, show_balloon: bool = True) -> None:
        self.url = url
        self.icon_path = icon_path
        self.show_balloon = show_balloon
        self.hinst = _kernel32.GetModuleHandleW(None)
        self.hwnd: int | None = None
        self.hicon: int | None = None
        self._owns_icon = False
        self._tray_added = False
        self._last_open_at = 0.0
        self._wm_taskbar_created = _user32.RegisterWindowMessageW("TaskbarCreated")
        self._wndproc = WNDPROC(self._on_message)

    def open_console(self) -> None:
        now = time.time()
        if now - self._last_open_at < 1.0:
            return
        self._last_open_at = now
        threading.Thread(target=open_in_browser, args=(self.url,), daemon=True).start()

    def _restart_worker(self) -> None:
        def _do():
            try:
                req = urllib.request.Request(
                    self.url.rstrip("/") + "/api/admin/worker/restart",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15):
                    pass
                self._notify("Doubao2API", "已触发重启内置浏览器（按需 1 页保活）")
            except Exception as exc:
                logs.warn("server", "托盘重启浏览器失败: %s" % exc)

        threading.Thread(target=_do, daemon=True).start()

    def _load_icon(self) -> None:
        if self.icon_path and os.path.isfile(self.icon_path):
            h = _user32.LoadImageW(
                None, self.icon_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE
            )
            if h:
                self.hicon = h
                self._owns_icon = True
                return
        self.hicon = _user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
        self._owns_icon = False

    def _make_nid(self, flags: int, tip: str = "", info_title: str = "", info_text: str = "") -> NOTIFYICONDATAW:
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
            nid.dwInfoFlags = NIIF_INFO
            nid.uTimeoutOrVersion = 2500
        return nid

    def _add_tray_icon(self, balloon: bool = False) -> None:
        if not self.hwnd:
            return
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

    def _notify(self, title: str, text: str) -> None:
        if not self.hwnd or not self._tray_added:
            return
        nid = self._make_nid(NIF_INFO, info_title=title, info_text=text)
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
        if msg == WM_TRAYICON:
            ev = lparam & 0xFFFF
            if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self.open_console()
                return 0
            if ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_context_menu()
                return 0
        elif msg == WM_CLOSE:
            self._remove_tray_icon()
            _user32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_DESTROY:
            self._remove_tray_icon()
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

        self.hwnd = _user32.CreateWindowExW(
            0, cls_name, "Doubao2API Tray", 0,
            0, 0, 0, 0,
            None, None, self.hinst, None,
        )
        if not self.hwnd:
            raise OSError("CreateWindowExW failed: %d" % ctypes.get_last_error())

        self._add_tray_icon(balloon=self.show_balloon)
        doubao_server.set_show_window_callback(self.open_console)
        try:
            msg = wintypes.MSG()
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            doubao_server.set_show_window_callback(None)
            self._remove_tray_icon()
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
    args = ap.parse_args()

    cfg = app_config.load()
    if args.listen:
        h, _, p = args.listen.rpartition(":")
        host = h or "127.0.0.1"
        port_num = int(p)
    else:
        host, port_num = cfg["host"], int(cfg["port"])

    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = "http://%s:%d/" % (connect_host, port_num)

    probe = _probe_existing_instance(host, port_num)
    if probe == "woken":
        return 0
    if probe == "console":
        open_in_browser(url)
        return 0
    if probe == "legacy":
        _user32.MessageBoxW(
            None,
            "检测到本机 %s:%d 已被旧进程占用。\n请先关闭之前的旧窗口或进程后再启动。" % (connect_host, port_num),
            "Doubao2API — 端口占用提示",
            MB_OK | MB_ICONWARNING,
        )
        return 2

    headless_override = False if args.show_browser else None
    doubao_server.prepare_runtime(
        listen="%s:%d" % (host, port_num),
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
    server_thread = threading.Thread(
        target=uvi_server.run, name="uvicorn-tray", daemon=True
    )
    server_thread.start()
    if not _wait_http_ready(host, port_num, timeout=12.0):
        logs.warn("server", "本地 HTTP 服务在 12 秒内未就绪，请检查端口或日志 -> %s" % url)
    else:
        logs.info("server", "轻量托盘服务已启动（无 WebView2/.NET 壳） -> %s" % url)

    if not args.minimized:
        open_in_browser(url)

    try:
        tray = NativeTrayApp(url=url, icon_path=ICON_PATH, show_balloon=args.minimized)
        tray.run()
    except Exception as exc:
        logs.warn("server", "系统托盘初始化异常 (%s)，保持后台 HTTP 服务运行 -> %s" % (exc, url))
        try:
            while server_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    finally:
        logs.close()
        uvi_server.should_exit = True
        server_thread.join(timeout=4.0)
        doubao_server.shutdown_runtime()

    return 0


if __name__ == "__main__":
    sys.exit(main())
