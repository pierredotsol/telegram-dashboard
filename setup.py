#!/usr/bin/env python3
"""Installs your own Telegram Dashboard and opens it. Start it with ./setup.sh (that script makes .venv first).

No questions here: the board opens in your browser and walks you through the setup there.
Everything stays on this Mac: settings.json, your logins in ~/.telegram-dashboard/, and a LaunchAgent that
starts the board when you log in.
"""
import json
import os
import plistlib
import re
import socket
import subprocess
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.join(ROOT, "settings.json")
PY = os.path.join(ROOT, ".venv", "bin", "python")


def port_free(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def main():
    settings = json.load(open(SETTINGS)) if os.path.exists(SETTINGS) else {}
    user = re.sub(r"[^a-z0-9]", "", os.environ.get("USER", "me").lower()) or "me"
    settings.setdefault("launch_agent", f"com.{user}.telegram-dashboard")
    settings.setdefault("telegram_session", "~/.telegram-dashboard/telegram")
    settings.setdefault("secrets_file", "~/.telegram-dashboard/secrets.env")
    if "port" not in settings:
        settings["port"] = next(p for p in range(8787, 8800) if port_free(p))
    with open(SETTINGS, "w") as f:
        json.dump(settings, f, indent=2)
        f.write("\n")
    os.makedirs(os.path.expanduser("~/.telegram-dashboard"), mode=0o700, exist_ok=True)
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)

    label = settings["launch_agent"]
    plist = os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
    os.makedirs(os.path.dirname(plist), exist_ok=True)
    with open(plist, "wb") as f:
        plistlib.dump({"Label": label, "ProgramArguments": [PY, "-u", "server.py"], "WorkingDirectory": ROOT,
                       "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
                       "StandardOutPath": os.path.join(ROOT, "logs", "server.out.log"),
                       "StandardErrorPath": os.path.join(ROOT, "logs", "server.err.log")}, f)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", plist], check=True)

    url = f"http://localhost:{settings['port']}"
    for _ in range(30):   # wait until the board answers
        try:
            urllib.request.urlopen(url, timeout=2)
            break
        except OSError:
            time.sleep(1)
    else:
        print(f"The board didn't start. See {os.path.join(ROOT, 'logs', 'server.err.log')}")
        return
    print(f"Your board is running at {url}. Finish the setup there (about 5 minutes).")
    if not os.environ.get("TELEGRAM_DASHBOARD_NO_OPEN"):   # set by tests, so no browser tab opens
        subprocess.run(["open", url])


if __name__ == "__main__":
    main()
