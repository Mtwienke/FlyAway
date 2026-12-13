import fcntl
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]
EXPORT_DIR = ROOT / "data" / "analytics"
SNAPSHOT = EXPORT_DIR / "fares.json"


def refresh() -> None:
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    with (EXPORT_DIR / ".refresh.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with NamedTemporaryFile(dir=EXPORT_DIR, prefix=".fares-", delete=False) as output:
            temporary = Path(output.name)
            try:
                with Path(__file__).with_name("export.py").open("rb") as source:
                    subprocess.run(
                        ["docker", "compose", "-f", "compose.yaml", "exec", "-T", "flyaway", "python", "-"],
                        cwd=ROOT, stdin=source, stdout=output, check=True,
                    )
                output.close()
                temporary.chmod(0o644)  # Readable by the dashboard container's user.
                temporary.replace(SNAPSHOT)
            finally:
                temporary.unlink(missing_ok=True)
    print(f"Refreshed {SNAPSHOT}")


if __name__ == "__main__":
    try:
        refresh()
    except (OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Could not refresh FlyAway Analytics: {error}") from None
