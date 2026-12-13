#!/usr/bin/env python3
"""Build local sdist, wheel, standalone executable and SHA-256 checksums."""
import argparse
import hashlib
import json
from email.parser import BytesParser
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sbom(out, wheel, version):
    """CycloneDX inventory for the actual wheel, including hashes of packaged files."""
    with zipfile.ZipFile(wheel) as archive:
        metadata, = [f for f in archive.namelist() if f.endswith(".dist-info/METADATA")]
        info = BytesParser().parsebytes(archive.read(metadata))
        if info.get_all("Requires-Dist"):
            raise SystemExit("unexpected runtime dependency in indiecode wheel")
        files = [{"type": "file", "name": path, "bom-ref": "file:" + path,
                  "hashes": [{"alg": "SHA-256", "content": hashlib.sha256(archive.read(path)).hexdigest()}]}
                 for path in sorted(archive.namelist()) if not path.endswith("/")]
    ref = "pkg:pypi/indiecode@" + version
    document = {"bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
                "metadata": {"component": {"type": "application", "bom-ref": ref, "purl": ref,
                                          "name": "indiecode", "version": version,
                                          "licenses": [{"license": {"id": "MIT"}}]}},
                "components": files, "dependencies": [{"ref": ref, "dependsOn": []}]}
    target = out / f"indiecode-{version}.cdx.json"
    target.write_text(json.dumps(document, indent=2) + "\n")
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-isolation", action="store_true",
                        help="use build dependencies already installed in the current environment")
    args = parser.parse_args()
    subprocess.run([sys.executable, "tools/bundle.py", "--check"], check=True, cwd=ROOT)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        command = [sys.executable, "-m", "build", "--outdir", tmp]
        if args.no_isolation:
            command.append("--no-isolation")
        subprocess.run(command, cwd=ROOT, check=True)
        wheel, = out.glob("*.whl")
        source, = out.glob("*.tar.gz")
        version = subprocess.check_output([sys.executable, "harness.py", "--version"],
                                          cwd=ROOT, text=True).split()[1]
        if not wheel.name.startswith(f"indiecode-{version}-") or source.name != f"indiecode-{version}.tar.gz":
            raise SystemExit("package and runtime versions disagree")
        with zipfile.ZipFile(wheel) as archive:
            for path in (ROOT / "indiecode").rglob("*.py"):
                if archive.read(path.relative_to(ROOT).as_posix()) != path.read_bytes():
                    raise SystemExit(f"wheel content differs for {path}")
        executable = out / f"indiecode-{version}.pyz"
        shutil.copy(ROOT / "harness.py", executable)
        artifacts = (executable, source, wheel, sbom(out, wheel, version))
        checks = out / "SHA256SUMS"
        checks.write_text("".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
                                  for p in artifacts))
        dest = ROOT / "dist"
        dest.mkdir(exist_ok=True)
        for artifact in (*artifacts, checks):
            shutil.copy(artifact, dest / artifact.name)
        print(checks.read_text(), end="")


if __name__ == "__main__":
    main()
