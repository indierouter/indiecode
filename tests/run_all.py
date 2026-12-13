#!/usr/bin/env python3
"""Test entry point: offline by default; live-model pty smokes are opt-in."""
import argparse
import os
import subprocess
import tempfile
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OFFLINE = sorted(p.name for p in HERE.glob("test_*.py")) + ["tui_tool_abort_smoke.py"]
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
        with tempfile.TemporaryDirectory() as home:
            env = os.environ.copy()
            if name in OFFLINE:
                # Keep developer credentials, plugins and provider overrides out of tests.
                env = {k: v for k, v in env.items() if not k.startswith(("HARNESS_", "INDIECODE_"))
                       and not k.endswith("_API_KEY")}
                env.update(HOME=home, NO_PROXY="localhost,127.0.0.1", no_proxy="localhost,127.0.0.1")
            result = subprocess.run([sys.executable, str(HERE / name)], timeout=240, env=env,
                                    cwd=home if name in OFFLINE else None)
        if result.returncode:
            raise SystemExit(result.returncode)
    print(f"\nPASS: {len(tests)} test scripts")


if __name__ == "__main__":
    main()
