#!/usr/bin/env python3
"""Builds the module models of the PEERDIR closure of the given modules for
one platform and reports: modules by type, sources, sources found nowhere,
peers without a matching variant, other leaf calls the model ignores.

A multimodule peer is the first variant whose tag (MODULE_TAG, else the
variant name) is in the PEERDIR_TAGS of the consumer.

Usage: check_model.py ROOT PLATFORM DIR...
"""

import collections
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import confeval  # noqa: E402
import evaluate  # noqa: E402
import model  # noqa: E402


class Graph:
    def __init__(self, root, platform):
        self.root = root
        self.platform = platform
        conf = confeval.Conf(root, evaluate.PLATFORMS[platform], None, evaluate.overrides(root),
                             evaluate.TOOLCHAINS[platform])
        self.ev = evaluate.Evaluator(root, platform, {}, conf)
        self.variants = {}      # dir -> [Module]
        self.errors = []

    def models(self, d):
        got = self.variants.get(d)
        if got is None:
            rel = os.path.join(d, "ya.make")
            if not os.path.exists(os.path.join(self.root, rel)):
                got = []
            else:
                got = [model.build(e, self.root) for e in self.ev.run_all(rel)]
            self.variants[d] = got
        return got

    def peer(self, consumer, d):
        ms = self.models(d)
        if not ms:
            return None
        if len(ms) == 1:
            return ms[0]
        tags = consumer.vars.get("PEERDIR_TAGS", "").split()
        for m in ms:
            if (m.vars.get("MODULE_TAG") or m.module) in tags:
                return m
        return None

    def peers(self, m):
        """The modules m depends on: its PEERDIRs and .PEERDIRSELF variants."""
        out = []
        for p in m.peerdirs:
            got = self.peer(m, p)
            if got is not None:
                out.append(got)
        for v in m.self_peers:
            out.extend(x for x in self.models(m.path) if x.module == v)
        return out

    def tools(self, m):
        """The programs the commands of m run (${tool:DIR}), built for the
        host: the Program variant of each tool directory."""
        out = []
        for c in m.commands:
            for d in c.tools:
                got = [x for x in self.models(d) if x.node_type == "Program"]
                if got and got[0] not in out:
                    out.append(got[0])
        return out

    def deps(self, m):
        """Everything building m needs: peers and tools."""
        return self.peers(m) + [t for t in self.tools(m)]


def main():
    root = os.path.abspath(sys.argv[1])
    platform = sys.argv[2]
    g = Graph(root, platform)
    todo = []
    for d in sys.argv[3:]:
        ms = g.models(os.path.normpath(d))
        todo.extend(ms[:1])
    seen = {}
    no_variant = collections.Counter()
    missing = collections.Counter()
    while todo:
        m = todo.pop()
        key = (m.path, m.module)
        if key in seen:
            continue
        seen[key] = m
        for p in m.peerdirs:
            got = g.peer(m, p)
            if got is None:
                if g.models(p):
                    no_variant["%s (%s from %s)" % (p, "/".join(x.module for x in g.models(p)), m.module)] += 1
                else:
                    missing[p] += 1
                continue
            todo.append(got)
    kinds = collections.Counter(m.module for m in seen.values())
    nsrc = sum(len(m.sources) for m in seen.values())
    ngen = sum(1 for m in seen.values() for s in m.sources if s.generated)
    nglob = sum(1 for m in seen.values() for s in m.sources if s.is_global)
    unresolved = [(m.path, u) for m in seen.values() for u in m.unresolved]
    leaves = collections.Counter()
    for m in seen.values():
        for k, v in m.leaves.items():
            leaves[k] += v
    print("platform %s: %d modules, %d sources (%d generated, %d GLOBAL), %d commands"
          % (platform, len(seen), nsrc, ngen, nglob, sum(len(m.commands) for m in seen.values())))
    print("modules: " + " ".join("%s:%d" % kv for kv in kinds.most_common()))
    print("peers without a ya.make: %d" % len(missing))
    for k, v in missing.most_common(15):
        print("  %s (%d)" % (k, v))
    print("peers without a matching variant: %d" % len(no_variant))
    for k, v in no_variant.most_common(15):
        print("  %s (%d)" % (k, v))
    print("sources found nowhere: %d" % len(unresolved))
    for p, u in unresolved[:25]:
        print("  %s: %s" % (p, u))
    print("other leaf calls: " + " ".join("%s:%d" % kv for kv in leaves.most_common(60)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
