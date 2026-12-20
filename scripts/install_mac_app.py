"""Build ~/Applications/Ultron.app and optionally register its login LaunchAgent.

Run with:
    .venv/bin/python scripts/install_mac_app.py --install-launch-agent
"""

from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import stat
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_PATH = Path.home() / "Applications" / "Ultron.app"
PLIST_LABEL = "com.openultron.mac"
LAUNCH_AGENT_PATH = Path.home() / "Library" / "LaunchAgents" / f"{PLIST_LABEL}.plist"
ICON_SRC = REPO_ROOT / "frontend" / "src-tauri" / "icons" / "icon.icns"
CONFIG_DIR = Path.home() / ".openjarvis"


def build_app() -> Path:
    macos_dir = APP_PATH / "Contents" / "MacOS"
    res_dir = APP_PATH / "Contents" / "Resources"
    macos_dir.mkdir(parents=True, exist_ok=True)
    res_dir.mkdir(parents=True, exist_ok=True)

    if ICON_SRC.exists():
        shutil.copy2(ICON_SRC, res_dir / "icon.icns")

    info = {
        "CFBundleName": "Ultron",
        "CFBundleDisplayName": "Ultron",
        "CFBundleIdentifier": "com.openultron.maclauncher",
        "CFBundleVersion": "1.0.0",
        "CFBundleShortVersionString": "1.0.0",
        "CFBundleExecutable": "Ultron",
        "CFBundlePackageType": "APPL",
        "CFBundleIconFile": "icon.icns",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        "NSMicrophoneUsageDescription": (
            "Ultron listens locally on your Mac for the wake phrase 'charge the Ultron'. "
            "Microphone audio never leaves your Mac."
        ),
        "NSAppleEventsUsageDescription": (
            "Ultron uses Apple Events only when you ask to quit a specific Mac app."
        ),
    }
    with open(APP_PATH / "Contents" / "Info.plist", "wb") as f:
        plistlib.dump(info, f)

    py = REPO_ROOT / ".venv" / "bin" / "python"
    launcher = macos_dir / "Ultron"
    launcher.write_text(
        "#!/bin/sh\n"
        'export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"\n'
        f'exec "{py}" -m ultron.ultron_mac "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    r = subprocess.run(
        ["codesign", "--force", "--deep", "--sign", "-", str(APP_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        print(f"Warning: ad-hoc codesign returned {r.returncode}: {r.stderr.strip()}")
    return APP_PATH


def install_launch_agent() -> Path:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    LAUNCH_AGENT_PATH.parent.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": PLIST_LABEL,
        "ProgramArguments": ["/usr/bin/open", "-g", str(APP_PATH)],
        "RunAtLoad": True,
        "KeepAlive": False,
        "LimitLoadToSessionType": "Aqua",
        "StandardOutPath": str(CONFIG_DIR / "mac_launchagent.log"),
        "StandardErrorPath": str(CONFIG_DIR / "mac_launchagent.log"),
    }
    with open(LAUNCH_AGENT_PATH, "wb") as f:
        plistlib.dump(plist, f)

    uid = os.getuid()
    domain = f"gui/{uid}"
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{PLIST_LABEL}"],
        capture_output=True,
        check=False,
    )
    r = subprocess.run(
        ["launchctl", "bootstrap", domain, str(LAUNCH_AGENT_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        print(
            f"Note: launchctl bootstrap returned {r.returncode}: "
            f"{(r.stderr or r.stdout).strip()}"
        )
    return LAUNCH_AGENT_PATH


def main() -> None:
    if sys.platform != "darwin":
        raise SystemExit("install_mac_app.py is for macOS only.")
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--install-launch-agent",
        action="store_true",
        help="Install ~/Library/LaunchAgents/com.openultron.mac.plist for auto-start at login.",
    )
    args = parser.parse_args()
    app = build_app()
    print(f"Built app bundle: {app}")
    if args.install_launch_agent:
        la = install_launch_agent()
        print(f"Installed LaunchAgent: {la}")


if __name__ == "__main__":
    main()
