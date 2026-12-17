import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gateway.config import Store, UserError, launch_settings, read_servers
from gateway.runtime import Hub
from gateway.tray import DISCONNECT, OPEN, QUIT, Tray
from gateway.tunnel import TARGET, Foreground, Tunnel, classify, inspect_route


class FormatTests(unittest.TestCase):
    def test_paste_formats(self):
        for wrapper in ("mcpServers", "servers", "mcp_servers"):
            data = {wrapper: {"service": {"type": "stdio", "command": "node", "args": ["server.js"]}}}
            spec = launch_settings(read_servers(json.dumps(data))["service"])
            self.assertEqual(spec, {"command": "node", "args": ["server.js"]})
        with self.assertRaises(UserError):
            read_servers('{"servers":{},"mcpServers":{}}')
        with self.assertRaises(UserError):
            launch_settings({"command": "${workspaceFolder}/mcp.exe"})

    def test_existing_rules(self):
        host = "gateway.example.ts.net:8443"
        base = "https://" + host
        rule = {
            "AllowFunnel": {host: True},
            "TCP": {"8443": {"HTTPS": True}},
            "Web": {host: {"Handlers": {"/": {"Proxy": TARGET}}}},
        }
        self.assertEqual(classify({"TCP": {"443": {}}}, host), "free")
        self.assertEqual(classify({"Foreground": {"id": rule}}, host), "gateway")
        self.assertEqual(classify({"Foreground": {"id": rule, "second": rule}}, host), "busy")
        self.assertEqual(classify(rule, "another.ts.net:8443"), "busy")
        rule["Web"][host]["Handlers"]["/"]["Proxy"] = "http://127.0.0.1:8888"
        with (
            patch("gateway.tunnel.funnel.public_base", return_value=base),
            patch("gateway.tunnel.funnel.query", return_value=rule),
            self.assertRaisesRegex(UserError, "8443"),
        ):
            inspect_route(base)

    @unittest.skipUnless(os.name == "nt", "Windows Job Objects")
    def test_job_owns_only_new_process(self):
        # A Python child exits on unrecognized options. Keep it alive with a harmless local wrapper.
        import subprocess

        create = subprocess.Popen

        def fake(args, **kwargs):
            self.assertEqual(args[1:], ["funnel", "--https=8443", TARGET])
            return create([sys.executable, "-c", "import time;time.sleep(10)"], **kwargs)

        with patch("gateway.tunnel.subprocess.Popen", side_effect=fake):
            fg = Foreground()
            self.assertTrue(fg.alive())
            fg.close()
            fg.proc.wait(timeout=3)
            self.assertFalse(fg.alive())


@unittest.skipUnless(os.name == "nt", "Windows desktop")
class TrayTests(unittest.IsolatedAsyncioTestCase):
    async def test_right_click_builds_native_menu_and_quits(self):
        import win32con
        import win32gui

        commands = []

        def select_exit(menu, flags, x, y, reserved, hwnd, rect):
            commands.extend(
                win32gui.GetMenuItemID(menu, i) for i in range(win32gui.GetMenuItemCount(menu))
            )
            win32gui.PostMessage(hwnd, win32con.WM_COMMAND, commands[-1], 0)

        with tempfile.TemporaryDirectory() as d:
            hub = Hub(Store(Path(d) / "servers.json"))
            tray = Tray(hub)
            with (
                patch.object(win32gui, "Shell_NotifyIcon") as icon,
                patch.object(win32gui, "SetForegroundWindow"),
                patch.object(win32gui, "TrackPopupMenu", side_effect=select_exit),
            ):
                tray.thread.start()
                try:
                    async with asyncio.timeout(4):
                        while not tray.available and tray.thread.is_alive():
                            await asyncio.sleep(0.03)
                    self.assertTrue(tray.available)
                    event = icon.call_args.args[1][3]
                    win32gui.PostMessage(tray.hwnd, event, 1, win32con.WM_RBUTTONUP)
                    await asyncio.wait_for(hub.shutdown.wait(), 2)
                    self.assertEqual(commands[:2], [OPEN, DISCONNECT])
                    self.assertEqual(commands[-1], QUIT)
                finally:
                    tray.stop()
                self.assertFalse(tray.thread.is_alive())
                self.assertEqual(icon.call_args.args[0], win32gui.NIM_DELETE)

    async def test_window_commands_and_cleanup(self):
        import win32con
        import win32gui

        with tempfile.TemporaryDirectory() as d:
            hub = Hub(Store(Path(d) / "servers.json"))
            hub.tunnel = Tunnel(hub)
            tray = Tray(hub)
            with (
                patch.object(win32gui, "Shell_NotifyIcon") as icon,
                patch("gateway.tray.subprocess.Popen") as run,
            ):
                tray.thread.start()
                try:
                    async with asyncio.timeout(4):
                        while not tray.available and tray.thread.is_alive():
                            await asyncio.sleep(0.03)
                    self.assertTrue(tray.available)
                    win32gui.PostMessage(tray.hwnd, win32con.WM_COMMAND, OPEN, 0)
                    await asyncio.sleep(0.1)
                    self.assertEqual(run.call_args.args[0][-1], "panel")
                    hub.backends["demo"].grant = object()
                    win32gui.PostMessage(tray.hwnd, win32con.WM_COMMAND, DISCONNECT, 0)
                    await asyncio.sleep(0.1)
                    self.assertFalse(hub.tunnel.routes())
                    self.assertFalse(hub.shutdown.is_set())
                    win32gui.PostMessage(tray.hwnd, win32con.WM_COMMAND, QUIT, 0)
                    await asyncio.wait_for(hub.shutdown.wait(), 2)
                finally:
                    tray.stop()
                self.assertFalse(tray.thread.is_alive())
                self.assertEqual(
                    [call.args[0] for call in icon.call_args_list], [win32gui.NIM_ADD, win32gui.NIM_DELETE]
                )
