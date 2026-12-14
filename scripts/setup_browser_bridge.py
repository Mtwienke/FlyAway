"""Create a private token and LaunchAgent configuration for this checkout."""
import argparse
import os
import plistlib
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
LABEL = "local.flyaway.browser"

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--headed", action="store_true", help="Run the managed Chrome window visibly")
    parser.add_argument("--tabs", type=int, choices=range(5), default=0, help="Reuse this many guarded Chrome tabs")
    options = parser.parse_args()
    arguments = [sys.executable, "-m", "flyaway.browser_bridge"]
    if options.headed:
        arguments.append("--headed")
    if options.tabs:
        arguments.extend(["--tabs", str(options.tabs)])
    DATA.mkdir(mode=0o700, exist_ok=True)
    token_file = DATA / "browser.env"
    try:
        with os.fdopen(os.open(token_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
            file.write(f"FLYAWAY_BROWSER_TOKEN={secrets.token_urlsafe(32)}\n")
    except FileExistsError:
        pass

    agent_path = DATA / f"{LABEL}.plist"
    try:
        with agent_path.open("xb") as file:
            plistlib.dump({
                "Label": LABEL,
                "WorkingDirectory": str(ROOT),
                "ProgramArguments": arguments,
                "RunAtLoad": True,
                "KeepAlive": True,
                "StandardOutPath": str(DATA / "browser-bridge.log"),
                "StandardErrorPath": str(DATA / "browser-bridge.log"),
            }, file)
    except FileExistsError:
        pass
    print(agent_path)
