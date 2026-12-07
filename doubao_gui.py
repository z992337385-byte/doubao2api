"""doubao2api — Native desktop app with system tray, close-to-background & autostart.

Features:
  - Custom window, taskbar & system-tray icon (assets/doubao2api.ico)
  - Clicking window [X] hides to the Windows system tray while keeping the API &
    Camoufox browser running in the background
  - System tray menu matching AIStudio2API:
      显示窗口 | 在浏览器中打开 | 开机自启动 | 退出
  - Single-instance wakeup: launching again while hidden in tray pops the
    existing window to the foreground instead of failing on port conflict
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
import winreg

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

# Give our window its own Windows AppUserModelID BEFORE creating any window so
# the taskbar uses our Doubao2API icon instead of grouping under pythonw.exe.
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
    return '"%s" -I "%s" --minimized' % (_pythonw_exe(), script)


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
    """Return 'free', 'woken' (existing tray window popped up), 'console' (CLI server), or 'legacy'."""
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

    # Ask the running instance to pop its tray window to the foreground.
    try:
        req = urllib.request.Request(base + "/api/admin/window/show", data=b"{}",
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            if payload.get("shown"):
                return "woken"
    except Exception:
        pass
    return "console"


# --------------------------------------------------------------------------
# WinForms Tray + Window Integration


def _run_webview_with_tray(url: str, start_minimized: bool) -> None:
    import webview
    try:
        import clr
    except Exception:
        os.environ["PYTHONNET_RUNTIME"] = "coreclr"
        import clr
    clr.AddReference("System.Windows.Forms")
    clr.AddReference("System.Drawing")
    import System.Windows.Forms as WinForms
    from System import Func, Type
    from System.Drawing import Icon

    state = {
        "quitting": False,
        "notified_tray": False,
        "tray": None,
    }

    window = webview.create_window(
        "Doubao2API",
        url,
        width=1180,
        height=780,
        min_size=(940, 620),
        hidden=start_minimized,
    )

    def _ui_invoke(fn) -> None:
        form = getattr(window, "native", None)
        if form is None:
            return
        try:
            if form.InvokeRequired:
                form.Invoke(Func[Type](fn))
            else:
                fn()
        except Exception as exc:
            logs.warn("server", "UI 线程调用异常: %s" % exc)

    def show_window() -> None:
        def _do_show():
            form = window.native
            form.Show()
            if form.WindowState == WinForms.FormWindowState.Minimized:
                form.WindowState = WinForms.FormWindowState.Normal
            form.BringToFront()
            form.Activate()
            try:
                ctypes.windll.user32.SetForegroundWindow(form.Handle.ToInt32())
            except Exception:
                pass
        _ui_invoke(_do_show)

    def hide_to_tray() -> None:
        def _do_hide():
            form = window.native
            form.Hide()
            tray = state.get("tray")
            if tray is not None and not state["notified_tray"]:
                state["notified_tray"] = True
                try:
                    tray.BalloonTipTitle = "Doubao2API 已转入后台运行"
                    tray.BalloonTipText = "接口服务仍在运行。左键托盘图标可恢复窗口，右键可彻底退出。"
                    tray.ShowBalloonTip(2200)
                except Exception:
                    pass
        _ui_invoke(_do_hide)

    def quit_app() -> None:
        state["quitting"] = True

        def _do_quit():
            tray = state.pop("tray", None)
            if tray is not None:
                try:
                    tray.Visible = False
                    tray.Dispose()
                except Exception:
                    pass
            try:
                window.native.Close()
            except Exception:
                pass
        _ui_invoke(_do_quit)

    def on_closing():
        if state["quitting"]:
            return True
        threading.Timer(0.02, hide_to_tray).start()
        return False

    window.events.closing += on_closing
    doubao_server.set_show_window_callback(show_window)

    def _bootstrap_tray() -> None:
        # Wait briefly for window.native (BrowserForm) to be initialised.
        for _ in range(50):
            if getattr(window, "native", None) is not None:
                break
            time.sleep(0.05)

        def _create_tray():
            form = window.native
            if os.path.isfile(ICON_PATH):
                try:
                    form.Icon = Icon(ICON_PATH)
                except Exception:
                    pass

            tray = WinForms.NotifyIcon()
            if os.path.isfile(ICON_PATH):
                tray.Icon = Icon(ICON_PATH)
            elif form.Icon is not None:
                tray.Icon = form.Icon
            tray.Text = "Doubao2API"

            menu = WinForms.ContextMenuStrip()

            item_show = WinForms.ToolStripMenuItem("显示窗口")
            item_show.Click += lambda _s, _e: show_window()
            menu.Items.Add(item_show)

            item_browser = WinForms.ToolStripMenuItem("在浏览器中打开")
            item_browser.Click += lambda _s, _e: webbrowser.open(url)
            menu.Items.Add(item_browser)

            menu.Items.Add(WinForms.ToolStripSeparator())

            item_autostart = WinForms.ToolStripMenuItem("开机自启动")
            item_autostart.Checked = is_autostart_enabled()

            def _toggle_autostart(_s, _e):
                target = not is_autostart_enabled()
                if set_autostart(target):
                    item_autostart.Checked = target

            def _refresh_check(_s, _e):
                item_autostart.Checked = is_autostart_enabled()

            item_autostart.Click += _toggle_autostart
            menu.Opening += _refresh_check
            menu.Items.Add(item_autostart)

            menu.Items.Add(WinForms.ToolStripSeparator())

            item_exit = WinForms.ToolStripMenuItem("退出")
            item_exit.Click += lambda _s, _e: quit_app()
            menu.Items.Add(item_exit)

            def _on_mouse_click(_s, args):
                if args.Button == WinForms.MouseButtons.Left:
                    show_window()

            tray.ContextMenuStrip = menu
            tray.MouseClick += _on_mouse_click
            tray.DoubleClick += lambda _s, _e: show_window()
            tray.Visible = True
            state["tray"] = tray

        _ui_invoke(_create_tray)

    try:
        webview.start(
            func=_bootstrap_tray,
            icon=ICON_PATH if os.path.isfile(ICON_PATH) else None,
        )
    finally:
        doubao_server.set_show_window_callback(None)
        tray = state.pop("tray", None)
        if tray is not None:
            try:
                tray.Visible = False
                tray.Dispose()
            except Exception:
                pass


# --------------------------------------------------------------------------
# Entrypoint


def main() -> int:
    ap = argparse.ArgumentParser(description="Doubao2API Desktop Window")
    ap.add_argument("--listen", default=None, help="override host:port from config.json")
    ap.add_argument("--session", default=app_config.SESSION_PATH)
    ap.add_argument("--refresh-session", action="store_true")
    ap.add_argument("--show-browser", action="store_true",
                    help="show the underlying Camoufox window for debugging")
    ap.add_argument("--no-worker", action="store_true",
                    help="open console without auto-starting Camoufox")
    ap.add_argument("--minimized", action="store_true",
                    help="start hidden in the system tray (used for boot autostart)")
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
        # Already running in tray — existing window has been brought to front.
        return 0

    owns_server = False
    uvi_server = None
    server_thread = None

    if probe == "free":
        owns_server = True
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
            target=uvi_server.run, name="uvicorn-gui", daemon=True
        )
        server_thread.start()
        _wait_http_ready(host, port_num, timeout=12.0)
        logs.info("server", "桌面端控制台已启动（支持关闭最小化到系统托盘） -> %s" % url)

    try:
        if probe == "legacy":
            import webview
            html = (
                "<!doctype html><meta charset='utf-8'>"
                "<body style='font-family:Microsoft YaHei,sans-serif;padding:36px;background:#f6f8fb;color:#111827;'>"
                "<h2 style='margin-top:0;'>端口 %d 正被旧进程占用</h2>"
                "<p style='line-height:1.7;color:#4b5563;'>检测到本机 <code>%s:%d</code> 已被占用。"
                "请先关闭之前的旧窗口或进程后再启动。</p>"
                "</body>" % (port_num, connect_host, port_num)
            )
            webview.create_window("Doubao2API — 端口占用提示", html=html, width=620, height=280)
            webview.start(icon=ICON_PATH if os.path.isfile(ICON_PATH) else None)
            return 2

        _run_webview_with_tray(url, start_minimized=args.minimized)
    except Exception as exc:
        logs.warn("server", "桌面窗口启动异常 (%s)，已自动改为系统浏览器打开: %s" % (exc, url))
        webbrowser.open(url)
        if owns_server and server_thread is not None:
            try:
                while server_thread.is_alive():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass
    finally:
        if owns_server:
            if uvi_server is not None:
                uvi_server.should_exit = True
            if server_thread is not None:
                server_thread.join(timeout=4.0)
            doubao_server.shutdown_runtime()

    return 0


if __name__ == "__main__":
    sys.exit(main())
