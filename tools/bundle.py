#!/usr/bin/env python3
"""Build the standalone single-file harness.py zipapp from indiecode/.

The generated file contains only package source and uses the system Python;
there are no third-party dependencies. Run after editing the package.
"""
import argparse
import ast
import shutil
import subprocess
import sys
import tempfile
import zipapp
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "indiecode"
TARGET = ROOT / "harness.py"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true",
                        help="also run package and bundled --version checks")
    args = parser.parse_args()
    sources = sorted(PACKAGE.rglob("*.py"))
    for source in sources:
        ast.parse(source.read_text(), filename=str(source))
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp) / "app"
        staging.mkdir()
        shutil.copytree(PACKAGE, staging / "indiecode",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (staging / "__main__.py").write_text(
            "from indiecode import main\n\nif __name__ == '__main__':\n    main()\n")
        zipapp.create_archive(staging, TARGET, interpreter="/usr/bin/env python3")
    TARGET.chmod(0o755)
    print(f"built {TARGET} from {len(sources)} modules ({TARGET.stat().st_size} bytes)")
    if args.check:
        subprocess.run([sys.executable, "-m", "indiecode", "--version"],
                       cwd=ROOT, check=True)
        subprocess.run([sys.executable, str(TARGET), "--version"], check=True)


if __name__ == "__main__":
    main()
