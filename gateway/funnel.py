"""Opt-in foreground Tailscale session. Never modify an existing listener or use reset."""

import http.client
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .config import EDGE, LOOPBACK
from .control import admin

EXE = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Tailscale" / "tailscale.exe"
PORT = "8443"


def query(*args):
    result = subprocess.check_output(
        [EXE, *args, "--json"],
        timeout=5,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(result)


def public_base():
    try:
        status = query("status")
        if status.get("BackendState") != "Running":
            return None
        dns = status["Self"]["DNSName"].rstrip(".").lower()
        if re.fullmatch(r"[a-z0-9.-]+\.ts\.net", dns):
            return f"https://{dns}:{PORT}"
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, TypeError, AttributeError):
        pass
    return None


def in_use(config):
    if not isinstance(config, dict):
        raise TypeError("无效的状态")
    if PORT in (config.get("TCP") or {}):
        return True
    for field in ("Web", "AllowFunnel"):
        if any(key.endswith(":" + PORT) for key in (config.get(field) or {})):
            return True
    return any(in_use(v) for v in (config.get("Foreground") or {}).values())


class PreflightError(Exception):
    pass


def preflight():
    state = admin("state")
    if not state["base"] or public_base() != state["base"]:
        raise PreflightError("请连接 Tailscale 并在面板重新检测。")
    enabled = {s["id"]: sorted(s["allowed"]) for s in state["servers"] if s["public"]}
    if not enabled:
        raise PreflightError("请先在面板为目标服务开启 Gemini 公网访问。")
    if in_use(query("serve", "status")) or in_use(query("funnel", "status")):
        raise PreflightError("8443 已有转发规则，请检查 Tailscale 配置。现有规则保持不变。")
    return enabled


def main():
    try:
        routes = preflight()
        print("准备临时开放本机网关的公网入口，所有已开启的路由均可通过 OAuth 连接。")
        for sid, tools in routes.items():
            print(sid, " → ", ", ".join(tools))
        if input("输入 OPEN 并回车启动，其他输入取消。\n").strip() != "OPEN":
            return 0
        if preflight() != routes:
            print("路由已变化，请重新检查。")
            return 1
        print("运行期间请保留这个窗口。按 Ctrl+C 停止临时转发，再到面板关闭公网访问。")
        return subprocess.call([EXE, "funnel", "--https=" + PORT, f"http://{LOOPBACK}:{EDGE}"])
    except (KeyboardInterrupt, EOFError):
        return 0
    except PreflightError as exc:
        print(str(exc))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
        http.client.HTTPException,
    ):
        print("无法读取网关或 Tailscale 状态，已取消。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
