#!/usr/bin/env python3
"""Evaluates every ya.make of the tree (or of the given subtrees) for every
platform with the global variables of the ymake configuration; reports errors, unexpanded variables and the condition variables no
platform sets (to review that they are rightly false).

Usage: check_eval.py ROOT [SUBTREE...]
"""

import collections
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import confeval  # noqa: E402
import evaluate  # noqa: E402
import yamake  # noqa: E402


def main():
    root = os.path.abspath(sys.argv[1])
    subtrees = sys.argv[2:]
    out = subprocess.run(["git", "-C", root, "ls-files", "--"] + (subtrees or ["."]),
                         capture_output=True, text=True, check=True).stdout
    files = [f for f in out.split("\n") if os.path.basename(f) == "ya.make"]
    cache = {}
    errors = []
    unknown = collections.Counter()
    unknown_where = {}
    cond_unset = collections.Counter()
    modules = collections.Counter()
    conf_cache = {}
    for plat in evaluate.PLATFORMS:
        conf = confeval.Conf(root, evaluate.PLATFORMS[plat], conf_cache, evaluate.overrides(root),
                             evaluate.TOOLCHAINS[plat])
        ev = evaluate.Evaluator(root, plat, cache, conf)
        for f in files:
            try:
                rs = ev.run_all(f)
            except (evaluate.EvalError, yamake.ParseError, OSError) as e:
                errors.append("%s [%s]: %s" % (f, plat, e))
                continue
            for r in rs:
                modules[r.module or "-"] += 1
                for u in r.unknown:
                    unknown[u] += 1
                    unknown_where.setdefault(u, f)
                for c in r.cond_unset:
                    cond_unset[c] += 1
    for e in sorted(set(errors))[:40]:
        print("ERROR", e)
    print("files %d x %d platforms, errors %d" % (len(files), len(evaluate.PLATFORMS), len(errors)))
    print("modules (evaluations over all platforms, multimodule variants apart):")
    print("  " + " ".join("%s:%d" % kv for kv in modules.most_common(60)))
    print("unexpanded variables:")
    for k, v in unknown.most_common(40):
        print("  %6d %-32s %s" % (v, k, unknown_where[k]))
    print("condition variables unset on every platform:")
    print("  " + " ".join("%s:%d" % kv for kv in cond_unset.most_common(80)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
