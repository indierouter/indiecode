#!/usr/bin/env python3
"""Test entry point: offline by default; live-model pty smokes are opt-in."""
import argparse
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OFFLINE = ["test_core.py", "test_tui.py", "test_integration.py", "test_server.py",
           "tui_tool_abort_smoke.py"]
LIVE = ["tui_pty_smoke.py", "tui_abort_smoke.py", "tui_perms_smoke.py",
        "tui_menu_smoke.py", "tui_scroll_smoke.py", "tui_model_smoke.py",
        "tui_md_smoke.py", "tui_markdown_smoke.py"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="run only live-model pty smokes")
    parser.add_argument("--all", action="store_true", help="run offline and live suites")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    tests = LIVE if args.live else OFFLINE + LIVE if args.all else OFFLINE
    if args.list:
        print("\n".join(tests))
        return
    for name in tests:
        print(f"\n=== {name} ===", flush=True)
        result = subprocess.run([sys.executable, str(HERE / name)], timeout=240)
        if result.returncode:
            raise SystemExit(result.returncode)
    print(f"\nPASS: {len(tests)} test scripts")


if __name__ == "__main__":
    main()
