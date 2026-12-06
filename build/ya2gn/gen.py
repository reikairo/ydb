#!/usr/bin/env python3
"""Generates BUILD.gn files from the module models (model.py) of the
closure (peers and tools) of the given directories, for the four platforms
of evaluate.PLATFORMS, merged: what every platform of a module has is
written as is, the rest under `if (current_os == ... && current_cpu == ...)`.

Per module variant (the first variant of a directory is named after the
directory, the others <dir>_<variant>):

    Library     static_library
    Program     executable
    GLOBAL SRCS a source_set <name>__whole the target depends on: GN gives
                the objects of a source_set under a static library to the
                final link, as ya links GLOBAL sources whole
    SRC(f flags), SRC_C_AVX2...
                a source_set <name>__f<N> per set of flags
    ADDINCL     config <name>__local (with the module's own flags);
                ONE_LEVEL: public_configs <name>__one_level; GLOBAL and the
                _GLOBAL flags: all_dependent_configs <name>__global
                (transitive, as ya's GLOBAL)

The commands of the modules (actions) are not generated yet.

Usage: gen.py ROOT OUT DIR...   (writes OUT/<dir>/BUILD.gn)
"""

import collections
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_flags  # noqa: E402
import check_model  # noqa: E402
import evaluate  # noqa: E402
import model  # noqa: E402

PLATFORMS = tuple(evaluate.PLATFORMS)
GN_OS = {"linux": "linux", "darwin": "mac"}
GN_CPU = {"x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}
# what a target compiles; headers are kept for `gn check` and IDEs
COMPILED = {"c", "cc", "cpp", "cxx", "C", "m", "mm", "S", "s",
            "o"}   # objects of RESOURCE (GLOBAL): GN links .o sources as they are
HEADERS = {"h", "hh", "hpp", "inc", "ipp"}
COMPILE_CONFIG = "//build/ya2gn/gn:compile"
TYPES = {"Library": "static_library", "Program": "executable"}


def gn_string(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def gn_path(p):
    """A path of the model (from the root, $(SOURCE_ROOT)/..., $(BUILD_ROOT)/...)
    as a GN string."""
    if p.startswith("$(BUILD_ROOT)"):
        return '"$root_gen_dir' + p[len("$(BUILD_ROOT)"):].replace('"', '\\"') + '"'
    if p.startswith("$(SOURCE_ROOT)"):
        p = p[len("$(SOURCE_ROOT)"):].lstrip("/")
    return gn_string("//" + p)


# the roots of ya in flags, as GN sees them (defined in the block that uses them)
ROOT_VARS = (("$(SOURCE_ROOT)", "_ya_source_root", 'rebase_path("//")'),
             ("$(BUILD_ROOT)", "_ya_build_root", "rebase_path(root_gen_dir)"),
             ("$(TOOL_ROOT)", "_ya_tool_root", "rebase_path(root_out_dir)"))


def gn_flag(f):
    s = gn_string(f)
    for ya, var, _ in ROOT_VARS:
        s = s.replace("\\" + ya, "$" + var)
    return s


def root_defs(body, indent="  "):
    """The definitions of the root variables `body` uses."""
    return "".join("%s%s = %s\n" % (indent, var, expr) for _, var, expr in ROOT_VARS if "$" + var in body)


def add_flag(target, attr, f):
    if model.UNSET_RE.search(f):
        return      # a reference to a variable nobody set
    if f.startswith("-D") and attr.startswith("cflags"):
        target.add("defines", [gn_flag(f[2:])])
    else:
        target.add(attr, [gn_flag(f)])


def ext(path):
    base = os.path.basename(path)
    return base.rsplit(".", 1)[1] if "." in base else ""


def platform_cond(platforms):
    """The GN condition true on exactly `platforms` (a subset of PLATFORMS)."""
    by_os = collections.defaultdict(set)
    for p in platforms:
        os_, cpu = p.split("-", 1)
        by_os[GN_OS[os_]].add(GN_CPU[cpu])
    all_cpus = collections.defaultdict(set)
    for p in PLATFORMS:
        os_, cpu = p.split("-", 1)
        all_cpus[GN_OS[os_]].add(GN_CPU[cpu])
    cpus = {frozenset(c) for c in by_os.values()}
    if len(cpus) == 1 and set(by_os) == set(all_cpus) and len(next(iter(cpus))) == 1:
        return 'current_cpu == "%s"' % next(iter(next(iter(cpus))))
    parts = []
    for os_, cs in sorted(by_os.items()):
        if cs == all_cpus[os_]:
            parts.append('current_os == "%s"' % os_)
        else:
            parts.extend('(current_os == "%s" && current_cpu == "%s")' % (os_, c) for c in sorted(cs))
    return " || ".join(parts)


class Target:
    """One GN target or config for one platform: kind, name, {attr: [str]}."""

    def __init__(self, kind, name):
        self.kind = kind
        self.name = name
        self.attrs = collections.OrderedDict()

    def add(self, attr, items):
        got = self.attrs.setdefault(attr, [])
        for i in items:
            if i not in got:
                got.append(i)


class Generator:
    def __init__(self, root):
        self.root = root
        self.graphs = {p: check_model.Graph(root, p) for p in PLATFORMS}
        # dir -> platform -> [Module] (the variants reached)
        self.reached = collections.defaultdict(lambda: collections.defaultdict(list))
        self.skipped = collections.Counter()

    def closure(self, dirs):
        for p, g in self.graphs.items():
            todo = []
            for d in dirs:
                todo.extend(g.models(os.path.normpath(d))[:1])
            seen = set()
            while todo:
                m = todo.pop()
                key = (m.path, m.module)
                if key in seen:
                    continue
                seen.add(key)
                self.reached[m.path][p].append(m)
                todo.extend(g.deps(m))
        # per platform, the compile flags every module reached has
        self.common = {}
        for p in PLATFORMS:
            ms = [m for per in self.reached.values() for m in per.get(p, [])]
            got = {}
            for lang in ("cpp", "c"):
                sets = [set(m.compile.get(lang, [])) for m in ms]
                every = set.intersection(*sets) if sets else set()
                got[lang] = [f for f in (ms[0].compile.get(lang, []) if ms else []) if f in every]
            self.common[p] = got

    def common_config(self, dirs):
        """The text of build/ya2gn/gn/BUILD.gn: group("all") of the modules
        of `dirs` (the root target, see dotfile.gn) and config("compile")
        with the compile flags of the conf every module of a platform has."""
        roots = []
        for d in dirs:
            for p in PLATFORMS:
                ms = self.graphs[p].models(os.path.normpath(d))
                if ms and self.label(ms[0]) not in roots:
                    roots.append(self.label(ms[0]))
        by = {}
        for p in PLATFORMS:
            t = Target("config", "compile")
            cpp, c = self.common[p]["cpp"], self.common[p]["c"]
            for f in cpp:
                add_flag(t, "cflags" if f in c else "cflags_cc", f)
            for f in c:
                if f not in cpp:
                    add_flag(t, "cflags_c", f)
            by[p] = t
        body = merge(by)
        return ("# Generated by build/ya2gn/gen.py from the ymake conf; do not edit.\n\n"
                'group("all") {\n%s}\n\n' % _list("deps", "=", roots, "  ")
                + 'config("compile") {\n%s%s}\n' % (root_defs(body), body))

    def name(self, m):
        base = os.path.basename(m.path) or "root"
        variants = self.graphs[m.platform].models(m.path)
        if variants and variants[0].module == m.module:
            return base
        return base + "_" + m.module.lower()

    def label(self, m):
        n = self.name(m)
        if n == os.path.basename(m.path):
            return "//" + m.path
        return "//%s:%s" % (m.path, n)

    def targets(self, m):
        """The targets and configs of module m on its platform."""
        g = self.graphs[m.platform]
        name = self.name(m)
        out = []
        local = Target("config", name + "__local")
        one = Target("config", name + "__one_level")
        glob = Target("config", name + "__global")
        for d, scope, lang in m.addincl:
            if lang:
                continue
            path = gn_path(check_flags.norm_dir(d, self.root))
            {"global": glob, "one_level": one}.get(scope, local).add("include_dirs", [path])
        # the compile flags of the conf: what every module of the platform has
        # goes to the toolchain config (common_config), the rest here
        common = self.common.get(m.platform, {})
        cpp = [f for f in m.compile.get("cpp", []) if f not in common.get("cpp", ())]
        c = [f for f in m.compile.get("c", []) if f not in common.get("c", ())]
        for f in cpp:
            add_flag(local, "cflags" if f in c else "cflags_cc", f)
        for f in c:
            if f not in cpp:
                add_flag(local, "cflags_c", f)
        for f in m.flags.get("LDFLAGS", []):
            add_flag(local, "ldflags", f)
        for var, attr in (("USER_CFLAGS_GLOBAL", "cflags"), ("USER_CXXFLAGS_GLOBAL", "cflags_cc"),
                          ("USER_CONLYFLAGS_GLOBAL", "cflags_c"), ("LDFLAGS_GLOBAL", "ldflags")):
            for f in m.flags.get(var, []):
                add_flag(glob, attr, f)
        glob.add("ldflags", [gn_string(f) for f in m.flags.get("EXTRALIBS", [])])
        configs = [c for c in (local, one, glob)]
        own = [":" + c.name for c in configs]
        deps = [self.label(p) for p in g.peers(m) if p is not m]   # the conf peers some modules to themselves
        main = Target(TYPES.get(m.node_type, "group"), name)
        groups = collections.OrderedDict()   # (global, flags) -> [path]
        for s in m.sources:
            e = ext(s.path)
            if e in HEADERS and not s.is_global and not s.flags:
                main.add("sources", [gn_path(s.path)])
                continue
            if e not in COMPILED:
                if e not in model.SOURCE_EXTS:
                    self.skipped[e] += 1
                continue
            if not s.is_global and not s.flags:
                main.add("sources", [gn_path(s.path)])
            else:
                groups.setdefault((s.is_global, tuple(s.flags)), []).append(gn_path(s.path))
        subs = []
        for k, ((is_global, flags), paths) in enumerate(groups.items()):
            sub = Target("source_set", "%s__%s" % (name, "whole" if is_global and not flags else "f%d" % k))
            sub.add("sources", paths)
            sub.add("configs", [COMPILE_CONFIG] + own)
            for f in flags:
                if f.startswith("-D"):
                    sub.add("defines", [gn_string(f[2:])])
                else:
                    sub.add("cflags", [gn_string(f)])
            sub.add("deps", deps)
            subs.append(sub)
        main.add("configs", [COMPILE_CONFIG, ":" + local.name])
        main.add("public_configs", [":" + one.name])
        main.add("all_dependent_configs", [":" + glob.name])
        main.add("deps", deps + [":" + s.name for s in subs])
        out.extend(configs)
        out.append(main)
        out.extend(subs)
        return out

    def write_dir(self, d):
        """The text of d/BUILD.gn."""
        per = self.reached[d]
        # the variants in the order of the directory, the platforms they exist on
        order = []
        for p in PLATFORMS:
            for m in per.get(p, []):
                n = self.name(m)
                if n not in order:
                    order.append(n)
        blocks = collections.OrderedDict()    # target name -> (kind, {platform: Target})
        for p in PLATFORMS:
            for m in per.get(p, []):
                for t in self.targets(m):
                    kind, by = blocks.setdefault(t.name, (t.kind, {}))
                    by[p] = t
        variant_rank = {n: i for i, n in enumerate(order)}
        text = ["# Generated by build/ya2gn/gen.py from ya.make; do not edit.\n"]
        # configs empty on every platform are left out, and so are the
        # references to them
        empty = {":" + n for n, (kind, by) in blocks.items()
                 if kind == "config" and not any(any(t.attrs.values()) for t in by.values())}
        for kind, by in blocks.values():
            for t in by.values():
                for a in ("configs", "public_configs", "all_dependent_configs"):
                    if a in t.attrs:
                        t.attrs[a] = [c for c in t.attrs[a] if c not in empty]
                        if not t.attrs[a]:
                            del t.attrs[a]
        names = sorted(blocks, key=lambda n: (variant_rank.get(n.split("__")[0], 0), list(blocks).index(n)))
        for n in names:
            kind, by = blocks[n]
            if ":" + n in empty:
                continue
            body = merge(by)
            text.append("\n%s(%s) {\n%s%s}\n" % (kind, gn_string(n), root_defs(body), body))
        return "".join(text)


def merge(by):
    """The body of a target from {platform: Target}: the items all its
    platforms share as is, the others under conditions."""
    platforms = [p for p in PLATFORMS if p in by]
    attrs = []
    for p in platforms:
        for a in by[p].attrs:
            if a not in attrs:
                attrs.append(a)
    lines = []
    conds = collections.OrderedDict()     # condition -> [(attr, [items])]
    for a in attrs:
        items = []
        where = collections.OrderedDict()
        for p in platforms:
            for i in by[p].attrs.get(a, []):
                if i not in where:
                    where[i] = set()
                    items.append(i)
                where[i].add(p)
        common = [i for i in items if len(where[i]) == len(platforms)]
        rest = collections.OrderedDict()
        for i in items:
            if len(where[i]) != len(platforms):
                rest.setdefault(frozenset(where[i]), []).append(i)
        op = "+=" if a == "configs" else "="
        if common or (rest and op == "="):
            lines.append(_list(a, op, common, "  "))
        for ps, its in rest.items():
            conds.setdefault(platform_cond(ps), []).append((a, its))
    for c, parts in conds.items():
        lines.append("  if (%s) {\n" % c)
        for a, its in parts:
            lines.append(_list(a, "+=", its, "    "))
        lines.append("  }\n")
    return "".join(lines)


LABEL_ATTRS = {"deps", "public_deps", "configs", "public_configs", "all_dependent_configs"}


def _list(attr, op, items, indent):
    if attr in LABEL_ATTRS:
        items = [gn_string(i) for i in items]
    if not items:
        return "%s%s %s []\n" % (indent, attr, op)
    if len(items) == 1:
        return "%s%s %s [ %s ]\n" % (indent, attr, op, items[0])
    inner = "".join("%s  %s,\n" % (indent, i) for i in items)
    return "%s%s %s [\n%s%s]\n" % (indent, attr, op, inner, indent)


def main():
    root = os.path.abspath(sys.argv[1])
    out = os.path.abspath(sys.argv[2])
    gen = Generator(root)
    gen.closure(sys.argv[3:])
    n = 0
    for d in sorted(gen.reached):
        text = gen.write_dir(d)
        path = os.path.join(out, d, "BUILD.gn")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        n += 1
    path = os.path.join(out, "build/ya2gn/gn/BUILD.gn")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(gen.common_config(sys.argv[3:]))
    print("%d BUILD.gn written to %s (and build/ya2gn/gn/BUILD.gn)" % (n, out))
    if gen.skipped:
        print("sources of no compiled kind, by extension: %s" % dict(gen.skipped.most_common()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
