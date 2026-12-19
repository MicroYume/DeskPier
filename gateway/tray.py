"""A user-session notification icon. All mutations run on the gateway event loop."""

import asyncio
import subprocess
import sys
import threading

from .config import ROOT

OPEN, DISCONNECT, QUIT, EMERGENCY = 1, 2, 3, 4


class Tray:
    def __init__(self, hub):
        self.hub = hub
        self.loop = asyncio.get_running_loop()
        self.available = self.full_access = False
        self.hwnd = None
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self.run, name="gateway-tray", daemon=True)

    def set_access(self, active):
        self.full_access = active
        if self.available and self.hwnd:
            import win32con
            import win32gui
            try:
                win32gui.PostMessage(self.hwnd, win32con.WM_USER + 21, 0, 0)
            except win32gui.error:
                pass

    def dispatch(self, choice):
        if self.closed.is_set() or self.hub.shutdown.is_set():
            return
        if choice == OPEN:
            # Reopen by ticket, without sending the key or a URL through the command line.
            try:
                subprocess.Popen(
                    [sys.executable, "-X", "utf8", "-m", "gateway.control", "panel"],
                    cwd=ROOT,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except OSError:
                self.hub.log("gateway", "请双击「打开面板.bat」。")
        elif choice == EMERGENCY:
            self.hub.emergency_stop()
        elif choice in (DISCONNECT, QUIT):
            if choice == DISCONNECT:
                self.hub.disconnect_all(pause=True)
            else:
                self.hub.disconnect_all()
            if choice == QUIT:
                self.hub.shutdown.set()

    def run(self):
        try:
            self.messages()
        except Exception:  # noqa: BLE001 - optional desktop integration must not affect server startup
            # A desktop may not be available. Keep the local server and scripts usable.
            if not self.closed.is_set():
                self.loop.call_soon_threadsafe(
                    self.hub.log, "gateway", "托盘不可用，请双击「打开面板.bat」。"
                )
        finally:
            self.available = False

    def messages(self):
        import win32api
        import win32con as c
        import win32gui as gui

        instance = win32api.GetModuleHandle(None)
        icon = gui.LoadImage(
            0,
            str(ROOT / "gateway/static/gateway.ico"),
            c.IMAGE_ICON,
            0,
            0,
            c.LR_LOADFROMFILE | c.LR_DEFAULTSIZE,
        )
        event = c.WM_USER + 20
        taskbar = gui.RegisterWindowMessage("TaskbarCreated")

        def tooltip():
            return "DeskPier · 完整访问已开启" if self.full_access else "DeskPier"

        def show(hwnd):
            gui.Shell_NotifyIcon(
                gui.NIM_ADD,
                (hwnd, 1, gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP, event, icon, tooltip()),
            )
            self.available = True

        def receive(hwnd, msg, wparam, lparam):
            if msg == taskbar:
                show(hwnd)
            elif msg == event + 1:
                gui.Shell_NotifyIcon(gui.NIM_MODIFY, (hwnd, 1, gui.NIF_TIP, event, icon, tooltip()))
            elif msg == event:
                if lparam == c.WM_LBUTTONDBLCLK:
                    self.loop.call_soon_threadsafe(self.dispatch, OPEN)
                elif lparam == c.WM_RBUTTONUP:
                    menu = gui.CreatePopupMenu()
                    try:
                        gui.AppendMenu(menu, c.MF_STRING, OPEN, "打开管理面板")
                        gui.AppendMenu(menu, c.MF_STRING, DISCONNECT, "关闭全部公网访问")
                        if self.full_access:
                            gui.AppendMenu(menu, c.MF_DISABLED, 0, "完整访问已开启")
                        gui.AppendMenu(menu, c.MF_STRING, EMERGENCY, "紧急停止任务并撤销公网和完整访问")
                        gui.AppendMenu(menu, c.MF_SEPARATOR, 0, "")
                        gui.AppendMenu(menu, c.MF_STRING, QUIT, "停止 DeskPier 并退出")
                        x, y = gui.GetCursorPos()
                        gui.SetForegroundWindow(hwnd)
                        gui.TrackPopupMenu(menu, c.TPM_LEFTALIGN | c.TPM_RIGHTBUTTON, x, y, 0, hwnd, None)
                        gui.PostMessage(hwnd, c.WM_NULL, 0, 0)
                    finally:
                        gui.DestroyMenu(menu)
            elif msg == c.WM_COMMAND:
                self.loop.call_soon_threadsafe(self.dispatch, wparam & 0xFFFF)
            elif msg == c.WM_CLOSE:
                gui.DestroyWindow(hwnd)
            elif msg == c.WM_DESTROY:
                try:
                    gui.Shell_NotifyIcon(gui.NIM_DELETE, (hwnd, 1))
                finally:
                    gui.PostQuitMessage(0)
            else:
                return gui.DefWindowProc(hwnd, msg, wparam, lparam)
            return 0

        wc = gui.WNDCLASS()
        wc.hInstance = instance
        wc.lpszClassName = "GeminiMCPGatewayTray"
        wc.lpfnWndProc = receive
        wc.style = c.CS_DBLCLKS
        atom = gui.RegisterClass(wc)
        try:
            self.hwnd = gui.CreateWindow(atom, "DeskPier", 0, 0, 0, 0, 0, 0, 0, instance, None)
            if not self.closed.is_set():
                show(self.hwnd)
                gui.PumpMessages()
        finally:
            if self.hwnd and gui.IsWindow(self.hwnd):
                gui.DestroyWindow(self.hwnd)
            self.hwnd = None
            gui.UnregisterClass(wc.lpszClassName, instance)
            gui.DestroyIcon(icon)

    def stop(self):
        self.closed.set()
        if self.hwnd:
            import win32con
            import win32gui

            try:
                win32gui.PostMessage(self.hwnd, win32con.WM_CLOSE, 0, 0)
            except win32gui.error:
                pass
        self.thread.join(timeout=1)
