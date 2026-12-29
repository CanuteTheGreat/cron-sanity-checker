#!/usr/bin/env python3
"""Fixtures for ci/conformance.py (docs/CLI-STANDARD.md E8): prints one JSON line with the cases, then waits for stdin to close.
Local files only: this tool does not touch the network."""
import json
import os
import sys

work = sys.argv[1]
os.makedirs(work, exist_ok=True)
cases = {
    "clean": {"args": ["30 2 * * *"]},
    "findings": {"args": ["60 * * * *"]},
    "bad_input": {"args": ["--file", os.path.join(work, "does-not-exist.crontab")]},
}
print(json.dumps({"cases": cases}), flush=True)
sys.stdin.read()
