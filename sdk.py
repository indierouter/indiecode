#!/usr/bin/env python3
"""Compatibility wrapper for the packaged SDK."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from indiecode.sdk import *

if __name__ == "__main__":
    main()
