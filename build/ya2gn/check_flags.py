#!/usr/bin/env python3
"""Compares the include directories (-I) and defines (-D) of the C++
compilations of the module models with a `ya make -G` graph of the same
platform. The flags every C++ compilation of the graph has (the toolchain)
are left out; per module, the flags all its C++ compilations share are
compared (per-file flags fall out).

The model side: the module's ADDINCLs (and PEERDIR ADDINCL), the ONE_LEVEL
ones of its direct peers and the GLOBAL ones of all its peers transitively;
-D of USER_CFLAGS and USER_CXXFLAGS, and of the _GLOBAL parts of all peers
transitively.

Usage: check_flags.py ROOT GRAPH.json PLATFORM DIR...
"""

import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_model  # noqa: E402

SRC = "$(SOURCE_ROOT)"


def ya_flags(path):
    """Per module directory, the -I/-D all its C++ compilations share, less
    the flags of its toolchain (every compilation of the target, or of the
    host for directories ya builds only as host tools: those get -DNDEBUG
    from the host build type)."""
    g = json.load(open(path))
    per_dir = {False: collections.defaultdict(list), True: collections.defaultdict(list)}
    for n in g["graph"]:
        if n.get("kv", {}).get("p") != "CC" or not n.get("cmds"):
            continue
        args = n["cmds"][-1]["cmd_args"]
        if not args or not args[-1].endswith(".cpp"):
            continue
        fl = frozenset(a for a in args if a.startswith(("-I", "-D")))
        host = bool(n.get("host_platform"))
        per_dir[host][n.get("target_properties", {}).get("module_dir")].append(fl)
    every = {h: frozenset.intersection(*[f for fs in per_dir[h].values() for f in fs]) for h in per_dir}
    out = {d: frozenset.intersection(*fs) - every[True] for d, fs in per_dir[True].items()}
    out.update({d: frozenset.intersection(*fs) - every[False] for d, fs in per_dir[False].items()})
    return out, every[False] | every[True]


def norm_dir(d, root):
    root = root.rstrip("/")
    if d.startswith("$(BUILD_ROOT)") or d.startswith(SRC):
        return d.rstrip("/")
    if d.startswith("${ARCADIA_BUILD_ROOT}"):
        return "$(BUILD_ROOT)" + d[len("${ARCADIA_BUILD_ROOT}"):].rstrip("/")
    if d.startswith(root + "/"):
        d = d[len(root) + 1:]
    elif d == root:
        return SRC
    return SRC + "/" + os.path.normpath(d)


class Flags:
    def __init__(self, g, root):
        self.g = g
        self.root = root
        self.memo = {}

    def peers(self, m):
        return self.g.peers(m)

    def global_part(self, m, stack=()):
        """(includes, defines) m gives to everything that depends on it."""
        key = (m.path, m.module)
        got = self.memo.get(key)
        if got is not None:
            return got
        if key in stack:
            return set(), set()
        inc = {norm_dir(d, self.root) for d, scope, lang in m.addincl if scope == "global" and not lang}
        defs = {f for v in ("USER_CFLAGS_GLOBAL", "USER_CXXFLAGS_GLOBAL") for f in m.flags.get(v, [])
                if f.startswith("-D")}
        for p in self.peers(m):
            pi, pd = self.global_part(p, stack + (key,))
            inc |= pi
            defs |= pd
        self.memo[key] = (inc, defs)
        return inc, defs

    def own(self, m):
        inc = {norm_dir(d, self.root) for d, scope, lang in m.addincl if not lang}
        defs = {f for v in ("USER_CFLAGS", "USER_CXXFLAGS", "CFLAGS", "CXXFLAGS")
                for f in m.flags.get(v, []) if f.startswith("-D")}
        for p in self.peers(m):
            inc |= {norm_dir(d, self.root) for d, scope, lang in p.addincl if scope == "one_level" and not lang}
            pi, pd = self.global_part(p)
            inc |= pi
            defs |= pd
        return {"-I" + i for i in inc} | defs


def main():
    root = os.path.abspath(sys.argv[1])
    ya, every = ya_flags(sys.argv[2])
    g = check_model.Graph(root, sys.argv[3])
    todo = [g.models(os.path.normpath(d))[0] for d in sys.argv[4:]]
    seen = {}
    while todo:
        m = todo.pop()
        if (m.path, m.module) in seen:
            continue
        seen[(m.path, m.module)] = m
        todo.extend(g.deps(m))
    fl = Flags(g, root)
    compared = 0
    same = 0
    missing = collections.Counter()
    extra = collections.Counter()
    examples = {}
    for m in seen.values():
        if m.path not in ya:
            continue
        compared += 1
        mine = fl.own(m) - every
        theirs = ya[m.path]
        if mine == theirs:
            same += 1
            continue
        for f in theirs - mine:
            missing[f] += 1
            examples.setdefault(("-", f), m.path)
        for f in mine - theirs:
            extra[f] += 1
            examples.setdefault(("+", f), m.path)
    print("toolchain flags (in every C++ compilation): %d" % len(every))
    print("modules compared %d, equal %d" % (compared, same))
    print("flags ya has, the model lacks (modules):")
    for f, n in missing.most_common(25):
        print("  %4d %s  e.g. %s" % (n, f, examples[("-", f)]))
    print("flags the model has, ya lacks (modules):")
    for f, n in extra.most_common(25):
        print("  %4d %s  e.g. %s" % (n, f, examples[("+", f)]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
