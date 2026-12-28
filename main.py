#!/usr/bin/env python3
"""Sandbox entrypoint for Pasang Surut Trading (predicted-crypto-week-02).

The grader mounts this repository read-only at /bot and scores only
/output/PREDICTED.json, so this program does exactly one thing: copy
the bind-by-receipt file byte for byte from the repository root to
/output. It never writes anywhere near /bot, reads no secrets, and
needs no network. When run outside the sandbox (local check), it
falls back to the PREDICTED.json sitting beside this file and an
output/ folder in the working directory.
"""
import os
import shutil
import sys


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    source = "/bot/PREDICTED.json"
    if not os.path.exists(source):
        source = os.path.join(here, "PREDICTED.json")
    if os.path.isdir("/output"):
        destination = "/output/PREDICTED.json"
    else:
        os.makedirs("output", exist_ok=True)
        destination = os.path.join("output", "PREDICTED.json")
    shutil.copyfile(source, destination)
    print(f"copied {source} -> {destination} "
          f"({os.path.getsize(destination)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
