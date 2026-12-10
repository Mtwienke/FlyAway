"""Create a private token and LaunchAgent configuration for this checkout."""
import os
import plistlib
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
LABEL = "local.flyaway.browser"

if __name__ == "__main__":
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
                "ProgramArguments": [sys.executable, "-m", "flyaway.browser_bridge"],
                "RunAtLoad": True,
                "KeepAlive": True,
                "StandardOutPath": str(DATA / "browser-bridge.log"),
                "StandardErrorPath": str(DATA / "browser-bridge.log"),
            }, file)
    except FileExistsError:
        pass
    print(agent_path)
