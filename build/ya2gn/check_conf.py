#!/usr/bin/env python3
"""Parses build/ymake.core.conf and everything it imports; reports counts.

Usage: check_conf.py [ROOT]
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import yaconf  # noqa: E402
from yamake import ParseError  # noqa: E402


def walk(items, counts):
    for it in items:
        kind = type(it).__name__
        counts[kind] = counts.get(kind, 0) + 1
        for attr in ("body", "otherwise"):
            sub = getattr(it, attr, None)
            if isinstance(sub, list):
                walk(sub, counts)
        if isinstance(it, yaconf.When):
            for _, body in it.branches:
                walk(body, counts)


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else "."
    conf_root = os.path.join(root, "build")
    todo = ["${CONF_ROOT}/ymake.core.conf"]
    seen = set()
    counts = {}
    failed = 0
    while todo:
        p = todo.pop()
        real = p.replace("${CONF_ROOT}", conf_root)
        if real in seen:
            continue
        seen.add(real)
        if not os.path.exists(real):
            print("missing import", p)
            continue
        try:
            f = yaconf.parse_file(real, os.path.relpath(real, root))
        except ParseError as e:
            print(e)
            failed += 1
            continue
        walk(f.body, counts)
        stack = list(f.body)
        while stack:
            it = stack.pop()
            if isinstance(it, yaconf.Import):
                todo.append(it.path)
            for attr in ("body", "otherwise"):
                sub = getattr(it, attr, None)
                if isinstance(sub, list):
                    stack.extend(sub)
            if isinstance(it, yaconf.When):
                for _, body in it.branches:
                    stack.extend(body)
    print("files %d, failed %d" % (len(seen), failed))
    print(" ".join("%s:%d" % kv for kv in sorted(counts.items())))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
