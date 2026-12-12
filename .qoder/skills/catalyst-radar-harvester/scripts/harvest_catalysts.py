#!/usr/bin/env python3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from radar.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["--root", str(ROOT), "collect", *sys.argv[1:]]))
