#!/usr/bin/env python3
"""Compares the compiled sources of the module models (the PEERDIR closure
of DIR...) with a `ya make -G` graph of the same platform: per module
directory, the sources ya compiles that the model lacks ("missing") and the
ones the model has that ya does not compile ("extra"). Joined sources
(JOIN_SRCS) count as the files they join, on both sides.

Usage: check_graph.py ROOT GRAPH.json PLATFORM DIR...
"""

import base64
import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_model  # noqa: E402

SRC = "$(SOURCE_ROOT)/"
EXT = (".c", ".cc", ".cpp", ".cxx", ".C", ".s", ".S", ".asm", ".m", ".mm", ".sx")
JOINS = ("JOIN_SRCS", "JOIN_SRCS_GLOBAL", "FLAT_JOIN_SRCS_GLOBAL")


def ya_sources(path):
    g = json.load(open(path))
    joined = {}
    for n in g["graph"]:
        if n.get("kv", {}).get("p") in ("JS", "CP"):
            ins = [i[len(SRC):] for i in n["inputs"]
                   if i.startswith(SRC) and not i.startswith(SRC + "build/scripts/")]
            for o in n["outputs"]:
                joined[o] = ins
    out = collections.defaultdict(set)
    for n in g["graph"]:
        if n.get("kv", {}).get("p") not in ("CC", "AS"):
            continue
        d = n.get("target_properties", {}).get("module_dir")
        # the compiled file: a source, else a joined or copied one (copied
        # headers come first in the inputs and are skipped)
        ins = n.get("inputs", [])
        direct = [i[len(SRC):] for i in ins if i.startswith(SRC) and i.endswith(EXT)]
        if direct:
            out[d].add(direct[0])
            continue
        for i in ins:
            if i in joined and i.endswith(EXT):
                out[d].update(joined[i])
                break
    return out


def model_sources(m, root):
    out = set()
    for s in m.sources:
        if not s.generated and s.path.endswith(EXT):
            out.add(s.path)
        elif s.origin and s.origin.endswith(EXT) and not s.origin.startswith("$("):
            # a copy of a file of the tree (a copy of a generated one is not
            # a source on the ya side either)
            out.add(s.origin)
    for c in m.commands:
        if c.macro in JOINS:
            for a in c.frame.get("Src", []):
                for d in [m.path] + m.srcdirs + [""]:
                    rel = os.path.normpath(os.path.join(d, a)) if d else os.path.normpath(a)
                    if os.path.exists(os.path.join(root, rel)):
                        out.add(rel)
                        break
    return out


def main():
    root = os.path.abspath(sys.argv[1])
    ya = ya_sources(sys.argv[2])
    g = check_model.Graph(root, sys.argv[3])
    todo = [g.models(os.path.normpath(d))[0] for d in sys.argv[4:]]
    seen = {}
    while todo:
        m = todo.pop()
        if (m.path, m.module) in seen:
            continue
        seen[(m.path, m.module)] = m
        todo.extend(g.deps(m))
    mine = collections.defaultdict(set)
    for m in seen.values():
        mine[m.path] |= model_sources(m, root)
    dirs = set(ya) | set(mine)
    missing = {d: ya.get(d, set()) - mine.get(d, set()) for d in dirs}
    extra = {d: mine.get(d, set()) - ya.get(d, set()) for d in dirs}
    same = sum(len(ya.get(d, set()) & mine.get(d, set())) for d in dirs)
    print("ya: %d dirs, %d sources; model: %d dirs, %d sources; common %d"
          % (len(ya), sum(map(len, ya.values())), len(mine), sum(map(len, mine.values())), same))
    only_ya = sorted(d for d in ya if d not in mine)
    only_mine = sorted(d for d in mine if d not in ya and mine[d])
    print("dirs only in ya: %d %s" % (len(only_ya), " ".join(only_ya[:20])))
    print("dirs only in the model: %d %s" % (len(only_mine), " ".join(only_mine[:20])))
    bad = sorted((d for d in dirs if (missing[d] or extra[d]) and d in ya and d in mine),
                 key=lambda d: -(len(missing[d]) + len(extra[d])))
    print("dirs in both with differences: %d" % len(bad))
    for d in bad[:25]:
        print("  %s: missing %d %s; extra %d %s" % (
            d, len(missing[d]), " ".join(sorted(missing[d])[:3]),
            len(extra[d]), " ".join(sorted(extra[d])[:3])))
    compare_resources(sys.argv[2], seen.values())
    return 0


def ya_resources(path):
    """dir -> {('file', input, key) | ('kv', text)} of the objcopy commands
    (RESOURCE) of the graph."""
    g = json.load(open(path))
    out = collections.defaultdict(set)
    for n in g["graph"]:
        args = n["cmds"][-1]["cmd_args"] if n.get("cmds") else []
        if len(args) < 2 or not args[1].endswith("build/scripts/objcopy.py"):
            continue
        d = n.get("target_properties", {}).get("module_dir")
        opt, vals = None, {"--inputs": [], "--keys": [], "--kvs": []}
        for a in args[2:]:
            if a.startswith("--"):
                opt = a
                continue
            if opt in vals:
                vals[opt].append(a)
        keys = [base64.b64decode(k).decode() for k in vals["--keys"]]
        for i, k in zip(vals["--inputs"], keys):
            out[d].add(("file", i[len(SRC):] if i.startswith(SRC) else i, k))
        out[d].update(("kv", kv) for kv in vals["--kvs"])
    return out


def compare_resources(graph, models):
    ya = ya_resources(graph)
    mine = collections.defaultdict(set)
    for m in models:
        for c in m.commands:
            if c.macro == "RESOURCE":
                mine[m.path].update(("file", i, k) for i, k in zip(c.frame["Inputs"], c.frame["Keys"]))
                mine[m.path].update(("kv", kv) for kv in c.frame["Kvs"])
    dirs = set(ya) | set(mine)
    same = sum(len(ya[d] & mine[d]) for d in dirs)
    print("resources: ya %d, model %d, common %d" % (sum(map(len, ya.values())),
                                                    sum(map(len, mine.values())), same))
    for d in sorted(dirs):
        lack, more = ya[d] - mine[d], mine[d] - ya[d]
        if lack or more:
            print("  %s: ya only %d %s; model only %d %s" % (d, len(lack), sorted(lack)[:2],
                                                           len(more), sorted(more)[:2]))


if __name__ == "__main__":
    sys.exit(main())
