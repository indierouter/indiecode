#!/usr/bin/env python3
"""Build a reproducible, executable zipapp. --check never rewrites the target."""
import argparse
import ast
import io
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "indiecode"
TARGET = ROOT / "harness.py"


def build():
    stream = io.BytesIO()
    stream.write(b"#!/usr/bin/env python3\n")
    with zipfile.ZipFile(stream, "w") as archive:
        # Fixed timestamps and permissions make comparisons independent of checkout time.
        def add(name, payload):
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, payload)

        add("__main__.py", b"from indiecode import main\n\nif __name__ == '__main__':\n    main()\n")
        for source in sorted(PACKAGE.rglob("*.py")):
            payload = source.read_bytes()
            ast.parse(payload, filename=str(source))
            add(source.relative_to(ROOT).as_posix(), payload)
    return stream.getvalue()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true",
                        help="fail on a stale bundle and check both entrypoints")
    args = parser.parse_args()
    payload = build()
    if args.check:
        if not TARGET.is_file() or TARGET.read_bytes() != payload or not os.access(TARGET, os.X_OK):
            raise SystemExit("harness.py is stale or missing. Run python3 tools/bundle.py")
        for args in (["-m", "indiecode"], [str(TARGET)]):
            subprocess.run([sys.executable, *args, "--version"], cwd=ROOT, check=True)
        print("bundle matches package")
        return
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        path = Path(tmp) / TARGET.name
        path.write_bytes(payload)
        path.chmod(0o755)
        path.replace(TARGET)
    print(f"built {TARGET} ({len(payload)} bytes)")


if __name__ == "__main__":
    main()
