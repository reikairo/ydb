#!/usr/bin/env python3
"""Parses every ya.make and ya.make.inc of the tree; reports the failures.

Usage: check_parse.py [ROOT]
"""

import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import yamake  # noqa: E402


def yamake_files(root):
    out = subprocess.run(["git", "-C", root, "ls-files"], capture_output=True, text=True, check=True).stdout
    for f in out.split("\n"):
        base = os.path.basename(f)
        if base == "ya.make" or base.endswith(".inc") and "ya.make" in base:
            yield f


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else "."
    ok = 0
    failed = []
    for f in yamake_files(root):
        try:
            yamake.parse_file(os.path.join(root, f), f)
            ok += 1
        except yamake.ParseError as e:
            failed.append(str(e))
    for e in failed:
        print(e)
    print("parsed %d, failed %d" % (ok, len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
