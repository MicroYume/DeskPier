"""Windows launch commands. Only one-time tickets reach the browser address bar."""

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
import webbrowser

from .config import ADMIN, LOOPBACK, ROOT

KEY = ROOT / ".state" / "panel.key"


def secret():
    data = KEY.read_bytes()
    if os.name == "nt":
        import pywintypes
        import win32crypt

        try:
            data = win32crypt.CryptUnprotectData(data, None, None, None, 1)[1]
        except pywintypes.error as exc:
            raise OSError("无法解密管理凭证") from exc
    return data.decode()


def admin(action, **data):
    client = http.client.HTTPConnection(LOOPBACK, ADMIN, timeout=5)
    try:
        client.request(
            "POST",
            "/api/" + action,
            json.dumps(data),
            {"Content-Type": "application/json", "Authorization": "Bearer " + secret()},
        )
        response = client.getresponse()
        if response.status != 200:
            raise OSError("管理接口不可用")
        return json.loads(response.read())
    finally:
        client.close()


def online():
    try:
        admin("state")
        return True
    except (OSError, http.client.HTTPException, ValueError, KeyError, webbrowser.Error):
        return False


def launch():
    if online():
        return
    p = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-m", "gateway.server"],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    for _ in range(100):
        if online():
            return
        if p.poll() is not None:
            break
        time.sleep(0.2)
    raise OSError("启动失败")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["open", "start", "stop", "status", "panel"])
    args = parser.parse_args()
    try:
        if args.action == "stop":
            if not online():
                print("未连接到本机网关。")
                return 0
            admin("shutdown")
            for _ in range(100):
                if not KEY.exists():
                    print("网关已停止。")
                    return 0
                time.sleep(0.2)
            print("停止请求已发送，后台仍在退出。")
            return 1
        if args.action == "status":
            print("本机网关在线" if online() else "本机网关未连接")
            return 0
        if args.action != "panel":
            launch()
        if args.action in ("open", "panel"):
            ticket = admin("ticket")["value"]
            webbrowser.open(f"http://{LOOPBACK}:{ADMIN}/#{ticket}")
        print("本机网关已启动。")
        return 0
    except (OSError, http.client.HTTPException, ValueError, KeyError, webbrowser.Error):
        print("连接失败。请检查文件是否解压完整、servers.json 格式及端口 18766–18768 是否被其他网关占用。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
