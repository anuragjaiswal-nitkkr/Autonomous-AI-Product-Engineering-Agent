"""Stage 1 end-to-end smoke check.

    .\\.venv\\Scripts\\python.exe scripts\\smoke_stage1.py

Starts from a clean state (deletes runtime/sandbox.db and runtime/logs), then runs every
CLI command and prints its output. Exits with code 1 if any command fails.
"""

import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = PROJECT_ROOT / "runtime"

COMMANDS: list[list[str]] = [
    ["seed"],
    ["dashboard", "--from", "2026-11-01", "--to", "2026-11-30"],
    ["finance", "--from", "2026-11-01", "--to", "2026-11-30"],
    ["call", "--customer", "4", "--at", "2026-12-10T10:00"],
    ["call", "--customer", "4", "--at", "2026-12-10T19:30"],
    ["call", "--customer", "4", "--at", "2026-12-10T20:30"],
    ["settle", "--principal", "100000", "--outstanding", "100000", "--campaign", "DIWALI50"],
    ["settle", "--principal", "300", "--outstanding", "333.33", "--discount", "10"],
    ["notify", "--customer", "7", "--at", "2026-12-10T10:00"],
    ["notify", "--customer", "7", "--at", "2026-12-10T10:00", "--template", "payment_reminder_v1"],
]


def main() -> int:
    (RUNTIME_DIR / "sandbox.db").unlink(missing_ok=True)
    shutil.rmtree(RUNTIME_DIR / "logs", ignore_errors=True)

    failures = 0
    for args in COMMANDS:
        print(f"$ python -m sandbox_app {' '.join(args)}")
        result = subprocess.run(
            [sys.executable, "-m", "sandbox_app", *args],
            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=60,
        )
        print(result.stdout.rstrip())
        if result.returncode != 0:
            failures += 1
            print(f"  !! exit code {result.returncode}: {result.stderr.strip()}")
        print()

    print("SMOKE CHECK PASSED" if failures == 0 else f"SMOKE CHECK FAILED ({failures} command(s))")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
