#!/usr/bin/env python3
"""Compares the outputs of the commands of the module models (the closure of
DIR... over peers and tools) with the generating nodes of a `ya make -G`
graph of the same platform: per kind of node (kv "p": PB protoc, EN
enum_parser, CP copy, PR program run, PY objcopy, JS join...), how many of
its outputs some command of the model also has. Compilation, archiving and
linking (CC, AS, AR, LD) are left out, and so are resources (objcopy; their
files and keys are compared by check_graph).

Usage: check_cmds.py ROOT GRAPH.json PLATFORM DIR...
"""

import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_model  # noqa: E402

SKIP = ("CC", "AS", "AR", "LD")
SRC = "$(SOURCE_ROOT)/"


def norm_input(i):
    return i[len(SRC):] if i.startswith(SRC) else i


def ya_outputs(path, inputs=None):
    """{output: (kind, module_dir)} of the generating nodes; `inputs`, if
    given, gets {output: set of inputs of its node}."""
    g = json.load(open(path))
    out = {}
    for n in g["graph"]:
        kind = n.get("kv", {}).get("p")
        args = n["cmds"][-1]["cmd_args"] if n.get("cmds") else []
        if kind == "AR" and args and args[0].endswith("/archiver"):
            kind = "ARCHIVE"     # ARCHIVE(): tools/archiver, not a library
        elif kind == "LD" and args and args[0].endswith("/llvm-link"):
            kind = "LLVM_LINK"   # bitcode, not a program
        elif kind in SKIP or (len(args) > 1 and args[1].endswith("build/scripts/objcopy.py")):
            continue   # resources: check_graph compares their files and keys
        d = n.get("target_properties", {}).get("module_dir")
        for o in n.get("outputs", []):
            out[o] = (kind, d)
            if inputs is not None:
                inputs[o] = {norm_input(i) for i in n.get("inputs", [])}
    return out


def main():
    root = os.path.abspath(sys.argv[1])
    ya_inputs = {}
    ya = ya_outputs(sys.argv[2], ya_inputs)
    g = check_model.Graph(root, sys.argv[3])
    todo = [g.models(os.path.normpath(d))[0] for d in sys.argv[4:]]
    seen = {}
    while todo:
        m = todo.pop()
        if (m.path, m.module) in seen:
            continue
        seen[(m.path, m.module)] = m
        todo.extend(g.deps(m))
    mine = {}
    my_inputs = {}
    for m in seen.values():
        for c in m.commands:
            if c.macro == "RESOURCE":
                continue
            for o in c.outputs:
                mine[o] = (c.macro, m.path)
                my_inputs[o] = set(c.inputs)
    total = collections.Counter()
    found = collections.Counter()
    lack = collections.defaultdict(list)
    for o, (kind, d) in ya.items():
        total[kind] += 1
        if o in mine:
            found[kind] += 1
        else:
            lack[kind].append(o)
    print("kind   ya  model-has")
    for kind, n in total.most_common():
        print("%-4s %5d %5d   e.g. missing %s" % (kind, n, found[kind], " ".join(sorted(lack[kind])[:2])))
    # inputs of the commands found: the files ya reads that the model's
    # command lacks (headers found by ya's include scanning are expected)
    lacking = collections.Counter()
    lack_kind = collections.Counter()
    ex = {}
    checked = 0
    for o in ya:
        if o not in mine:
            continue
        checked += 1
        miss = {i for i in ya_inputs[o] - my_inputs[o]
                if not i.endswith((".h", ".hh", ".hpp", ".inc", ".ipp", ".h.txt"))}
        if miss:
            lack_kind[ya[o][0]] += 1
        for i in miss:
            key = i if i.startswith("build/") else os.path.splitext(i)[1] or i
            lacking[key] += 1
            ex.setdefault(key, (o, i))
    print("inputs: %d outputs checked; by kind, outputs whose command lacks a non-header input: %s"
          % (checked, dict(lack_kind)))
    for key, n in lacking.most_common(15):
        print("  %5d %s  e.g. %s <- %s" % (n, key, ex[key][0], ex[key][1]))
    dirs = {d for _, d in ya.values()}
    extra = collections.Counter()
    examples = {}
    for o, (macro, d) in mine.items():
        if o not in ya and d in dirs:
            extra[macro] += 1
            examples.setdefault(macro, o)
    print("outputs of the model ya lacks (in directories ya builds), by macro:")
    for macro, n in extra.most_common(20):
        print("  %5d %s  e.g. %s" % (n, macro, examples[macro]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
