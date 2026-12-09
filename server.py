#!/usr/bin/env python3
"""Compatibility wrapper for the packaged indiecode server."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from indiecode.server import *

if __name__ == "__main__":
    cli_main()
