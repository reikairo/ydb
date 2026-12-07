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
                ONE_LEVEL: config <name>__one_level, which the direct
                consumers name; GLOBAL and the _GLOBAL flags:
                public_configs <name>__global, carried through the
                public_deps of the peers (transitive, as ya's GLOBAL)
    commands    an action per command of a module (run_cmd.py runs it),
                which the targets reading its outputs depend on

The flags every module of a platform starts its flag list with are
config("compile") of //build/ya2gn/gn, those it ends it with
config("compile_tail"); the middle is the module's (the order counts).
A program links its archives in ya's order (link.py, <name>.link_order).
The -D flags of the build are the [flags] of the ya.conf
files of the tree (evaluate.overrides).

Usage: gen.py ROOT OUT DIR...   (writes OUT/<dir>/BUILD.gn)
"""

import collections
import json
import os
import re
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
COMPILE_TAIL = "//build/ya2gn/gn:compile_tail"
# the VCS data of the build ($(VCS)/vcs.json of ya), from git; made again
# when HEAD moves (the git files are the inputs)
VCS_JSON = "//build/ya2gn/gn:vcs_json"
VCS_JSON_ACTION = '''
action("vcs_json") {
  script = "//build/ya2gn/vcs_json.py"
  inputs = exec_script("//build/ya2gn/vcs_json.py", [ "--inputs", rebase_path("//") ], "list lines")
  outputs = [ "$root_gen_dir/vcs.json" ]
  args = [
    rebase_path("//"),
    rebase_path("$root_gen_dir/vcs.json", root_build_dir),
  ]
}
'''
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
ROOT_VARS = (("$(SOURCE_ROOT)", "_ya_source_root", 'get_path_info(rebase_path("//BUILD.gn"), "dir")'),
             ("$(BUILD_ROOT)", "_ya_build_root", "rebase_path(root_gen_dir)"),
             ("$(TOOL_ROOT)", "_ya_tool_root", "rebase_path(root_out_dir)"),
             # the same roots as ninja gives them to the compiler: relative to the build dir
             ("$(SOURCE_ROOT@rel)", "_ya_source_root_rel",
              'get_path_info(rebase_path("//BUILD.gn", root_build_dir), "dir")'),
             ("$(BUILD_ROOT@rel)", "_ya_build_root_rel", "rebase_path(root_gen_dir, root_build_dir)"))

# ya gives the compiler absolute paths and maps the roots away; ninja gives paths
# relative to the build dir (../src/ydb/..., gen/ydb/...), so each map of a root
# goes twice
PREFIX_MAPS = ("-fmacro-prefix-map=", "-fdebug-prefix-map=", "-ffile-prefix-map=")


def gn_flag(f):
    s = gn_string(f)
    for ya, var, _ in ROOT_VARS:
        s = s.replace("\\" + ya, "$" + var)
    return s


def root_defs(body, indent="  "):
    """The definitions of the root variables `body` uses."""
    return "".join("%s%s = %s\n" % (indent, var, expr) for _, var, expr in ROOT_VARS if "$" + var in body)


def _common_head(lists):
    """The longest list every list of `lists` starts with."""
    if not lists:
        return []
    n = min(len(l) for l in lists)
    first = lists[0]
    for i in range(n):
        if any(l[i] != first[i] for l in lists):
            return first[:i]
    return first[:n]


def add_lang_flags(target, cpp, c):
    """Adds the C++ flags `cpp` and the C flags `c` to `target`: a flag of
    both is cflags, a flag of one language is cflags_cc or cflags_c."""
    for f in cpp:
        add_flag(target, "cflags" if f in c else "cflags_cc", f)
    for f in c:
        if f not in cpp:
            add_flag(target, "cflags_c", f)


def add_flag(target, attr, f):
    if model.UNSET_RE.search(f):
        return      # a reference to a variable nobody set
    # defines apply to C and C++; a -D of one language stays a flag of it
    if f.startswith("-D") and attr == "cflags":
        target.add("defines", [gn_flag(f[2:])])
    elif attr == "ldflags" and f.startswith("-framework" + model.FLAG_ARG_SEP):
        # GN deduplicates frameworks itself and keeps "-framework X" whole
        target.add("frameworks", [gn_string(f.split(model.FLAG_ARG_SEP, 1)[1] + ".framework")])
    else:
        target.add(attr, [gn_flag(f)])
        if f.startswith(PREFIX_MAPS):
            for root in ("$(SOURCE_ROOT)", "$(BUILD_ROOT)"):
                if f.split("=", 1)[1].startswith(root):
                    rel = f.replace(root, root[:-1] + "@rel)", 1)
                    target.add(attr, [gn_flag(rel)])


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
        self.owner = {p: {} for p in PLATFORMS}    # generated file -> label of its action
        self.flags_memo = {}
        self.no_rule = collections.Counter()       # generated inputs no action makes, by macro
        self.no_tool = collections.Counter()       # tool directories without a program
        self.lang_memo = {}

    def closure(self, dirs):
        self.roots = {os.path.normpath(d) for d in dirs}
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
        # per platform and language, the compile flags every module reached
        # starts and ends its list with: (head, tail). The order of the flags
        # counts (-Wextra after -Wno-X turns X on again), so only a common
        # head and tail go to the shared configs, the middle stays the module's
        self.common = {}
        for p in PLATFORMS:
            ms = [m for per in self.reached.values() for m in per.get(p, [])]
            got = {}
            for lang in ("cpp", "c"):
                lists = [m.compile.get(lang, []) for m in ms]
                head = _common_head(lists)
                tail = _common_head([l[len(head):][::-1] for l in lists])[::-1]
                got[lang] = (head, tail)
            self.common[p] = got
        for p in PLATFORMS:
            for per in self.reached.values():
                for m in per.get(p, []):
                    for name, c in self.actions(m):
                        for o in c.outputs:
                            self.owner[p].setdefault(o, "//%s:%s" % (m.path, name))

    def actions(self, m):
        """[(action name, Command)] of module m: the commands with a command
        line and outputs; one whose outputs an earlier one makes is left out
        (GN allows one rule per file)."""
        out = []
        used = set()
        made = set()
        base = self.name(m)
        prefix = "$(BUILD_ROOT)/" + m.path + "/"
        for c in m.commands:
            if not c.argv or not c.outputs or all(o in made for o in c.outputs):
                continue
            made.update(c.outputs)
            first = c.outputs[0]
            rel = first[len(prefix):] if first.startswith(prefix) else first[len("$(BUILD_ROOT)/"):]
            n = base + "__" + re.sub(r"[^A-Za-z0-9_.+-]", "_", rel)
            while n in used:
                n += "_"
            used.add(n)
            out.append((n, c))
        return out

    def lang_includes(self, m, lang):
        """The directories of ADDINCL FOR <lang> a command of m sees: its own
        and the GLOBAL ones of its peers, transitively. For C (_C__INCLUDE,
        the C/C++ compilations) the ADDINCL without FOR, after the roots:
        own, ONE_LEVEL of the direct peers, GLOBAL of all peers."""
        if lang == "c":
            return self.c_includes(m)
        # every include list of ymake starts with the roots (-I=$(BUILD_ROOT)
        # -I=$(SOURCE_ROOT) of protoc, -I $(BUILD_ROOT) -I $(SOURCE_ROOT) of flatc)
        out = ["$(BUILD_ROOT)", "$(SOURCE_ROOT)"]
        for d, scope, l in m.addincl:
            d = check_flags.norm_dir(d, self.root)
            if l.lower() == lang and d not in out:
                out.append(d)
        for d in self._lang_global(m, lang, ()):
            if d not in out:
                out.append(d)
        return out

    def c_includes(self, m):
        out = ["$(BUILD_ROOT)", "$(SOURCE_ROOT)"]

        def add(d):
            d = check_flags.norm_dir(d, self.root)
            if d not in out:
                out.append(d)

        for d, scope, l in m.addincl:
            if not l:
                add(d)
        for p in self.graphs[m.platform].peers(m):
            if p is not m:
                for d, scope, l in p.addincl:
                    if not l and scope == "one_level":
                        add(d)
        for d in self._lang_global(m, "", ()):
            add(d)
        return out

    def peer_global_flags(self, m, var, stack):
        """The flags of the _GLOBAL variable `var` of m's peers, transitively."""
        key = (m.platform, m.path, m.module, var)
        got = self.flags_memo.get(key)
        if got is not None:
            return got
        if key in stack:
            return []
        out = []
        for p in self.graphs[m.platform].peers(m):
            if p is m:
                continue
            for f in list(p.flags.get(var, [])) + self.peer_global_flags(p, var, stack + (key,)):
                if f not in out:
                    out.append(f)
        self.flags_memo[key] = out
        return out

    def _lang_global(self, m, lang, stack):
        key = (m.platform, m.path, m.module, lang)
        got = self.lang_memo.get(key)
        if got is not None:
            return got
        if key in stack:
            return []
        out = []
        for p in self.graphs[m.platform].peers(m):
            if p is m:
                continue
            for d, scope, l in p.addincl:
                d = check_flags.norm_dir(d, self.root)
                if l.lower() == lang and scope == "global" and d not in out:
                    out.append(d)
            for d in self._lang_global(p, lang, stack + (key,)):
                if d not in out:
                    out.append(d)
        self.lang_memo[key] = out
        return out

    def action(self, m, name, c):
        """The action target of command c of module m."""
        g = self.graphs[m.platform]
        a = Target("action", name)
        a.attrs["script"] = [gn_string("//build/ya2gn/run_cmd.py")]
        a.add("outputs", [gn_path(o) for o in c.outputs])
        me = "//%s:%s" % (m.path, name)
        for i in c.inputs:
            if i.startswith("$(BUILD_ROOT)/"):
                own = self.owner[m.platform].get(i)
                if own is None:
                    self.no_rule[c.macro] += 1
                    continue
                if own != me:
                    a.add("deps", [own])
                    a.add("inputs", [gn_path(i)])
            elif os.path.exists(os.path.join(self.root, i)):
                a.add("inputs", [gn_path(i)])
        tools = {}
        for d in c.tools:
            prog = [x for x in g.models(d) if x.node_type == "Program"]
            if not prog:
                self.no_tool[d] += 1
                continue
            a.add("deps", [self.label(prog[0])])
            tools["$(TOOL:%s)" % d] = "$(BUILD_ROOT)/%s/%s" % (d, prog[0].name)
        includes = {}
        cmds = []
        for seg in c.argv:
            args = []
            for x in seg["args"]:
                for k, v in tools.items():
                    x = x.replace(k, v)
                mi = re.search(r"\$\(INCLUDE:([a-z0-9_]+)\)", x)
                if mi:
                    lang = mi.group(1)
                    if lang not in includes:
                        includes[lang] = self.lang_includes(m, lang)
                    pre, post = x[:mi.start()], x[mi.end():]
                    for d in includes[lang]:
                        if pre.endswith(" "):     # ${pre=-I :_FLATC__INCLUDE}: two words
                            args.extend([pre.strip(), d + post])
                        else:
                            args.append(pre + d + post)
                    continue
                args.append(x)
            if args and args[0] in ("clang", "clang++"):
                # the _GLOBAL flags of the peers, which ymake adds to the
                # module's own (USER_CFLAGS_GLOBAL...)
                lang_var = "USER_CXXFLAGS_GLOBAL" if args[0] == "clang++" else "USER_CONLYFLAGS_GLOBAL"
                extra = [f for var in ("USER_CFLAGS_GLOBAL", lang_var)
                         for f in self.peer_global_flags(m, var, ())
                         if f not in args and not model.UNSET_RE.search(f)]
                args[1:1] = extra
            env = {}
            for k, v in seg.get("env", {}).items():
                for t, path in tools.items():
                    v = v.replace(t, path)
                env[k] = v
            cmds.append(dict(seg, args=args, env=env))
        if includes or any(s["args"] and (s["args"][0] in ("clang", "clang++")
                                         or any(x.endswith("clang_wrapper.py") for x in s["args"]))
                           for s in cmds):
            # a command compiling with the include list of the module reads
            # the headers its peers generate (.pb.h...): it runs after the
            # peers, as the compilations of the module's own targets do
            a.add("deps", [self.label(p) for p in g.peers(m) if p is not m])
        spec = json.dumps({"outputs": c.outputs, "cmds": cmds}, sort_keys=True)
        a.attrs["args"] = ['"--source-root"', 'rebase_path("//")',
                           '"--build-root"', "rebase_path(root_gen_dir)",
                           '"--root"', '"JDK_ROOT=$jdk_root"',
                           '"--root"', '"CLANG_ROOT=$clang_bin_path/.."',
                           '"--root"', '"TARGET_TRIPLE=$ya_target_triple"',
                           '"--cc-flags=$ya_cc_flags"',
                           gn_string(spec)]
        return a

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
        bodies = []
        for part in (0, 1):
            by = {}
            for p in PLATFORMS:
                t = Target("config", "compile")
                add_lang_flags(t, self.common[p]["cpp"][part], self.common[p]["c"][part])
                by[p] = t
            bodies.append(merge(by))
        head, tail = bodies
        return ("# Generated by build/ya2gn/gen.py from the ymake conf; do not edit.\n\n"
                'group("all") {\n%s}\n\n' % _list("deps", "=", roots, "  ")
                # ymake starts the include list of every module with the build
                # and the source roots (the -I$(BUILD_ROOT) -I$(SOURCE_ROOT)
                # of every compilation in the ya graph)
                + 'config("compile") {\n  include_dirs = [\n    "$root_gen_dir",\n    "//",\n  ]\n%s%s}\n'
                % (root_defs(head), head)
                + '\nconfig("compile_tail") {\n%s%s}\n' % (root_defs(tail), tail)
                + VCS_JSON_ACTION)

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

    def link_order(self, m):
        """The directories of the libraries program m links, in ya's order:
        a library after the libraries it depends on (a post-order walk of
        the PEERDIRs; checked against the ya graph: no library comes before
        one it depends on)."""
        out = []
        for x in self.link_closure(m):
            if x is not m and x.node_type == "Library" and x.path not in out:
                out.append(x.path)
        return out

    def link_closure(self, m):
        """Program m and the modules it peers, directly or not, in post-order."""
        g = self.graphs[m.platform]
        out, seen = [], set()
        todo = [(m, iter(g.peers(m)))]
        seen.add((m.path, m.module))
        while todo:
            x, it = todo[-1]
            p = next(it, None)
            if p is None:
                todo.pop()
                out.append(x)
                continue
            if (p.path, p.module) not in seen:
                seen.add((p.path, p.module))
                todo.append((p, iter(g.peers(p))))
        return out

    def link_plugin_files(self, m):
        """The LD_PLUGIN scripts (.pyplugin) and their inputs (.pyres: the
        python packs) the modules of program m make: [(kind, path)], kind
        "plugin" or "input" (ya: --start-plugins, --start-plugin-inputs of
        link_exe.py)."""
        out = []
        for x in self.link_closure(m):
            for c in x.commands:
                for o in c.outputs:
                    kind = {".pyplugin": "plugin", ".pyres": "input"}.get(os.path.splitext(o)[1])
                    if kind and (kind, o) not in out:
                        out.append((kind, o))
        return out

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
        common = self.common[m.platform]
        mid = {}
        for lang in ("cpp", "c"):
            head, tail = common[lang]
            got = m.compile.get(lang, [])
            mid[lang] = got[len(head):len(got) - len(tail)]
        add_lang_flags(local, mid["cpp"], mid["c"])
        # LDFLAGS(...) is SET_APPEND(LDFLAGS_GLOBAL ...): the flags go to the
        # final link of every program the library is in
        for var, attr in (("USER_CFLAGS_GLOBAL", "cflags"), ("USER_CXXFLAGS_GLOBAL", "cflags_cc"),
                          ("USER_CONLYFLAGS_GLOBAL", "cflags_c"), ("LDFLAGS", "ldflags"),
                          ("LDFLAGS_GLOBAL", "ldflags")):
            for f in model.join_flag_args(m.flags.get(var, [])):
                add_flag(glob, attr, f)
        for f in model.join_flag_args(m.flags.get("EXTRALIBS", [])):
            add_flag(glob, "ldflags", f)
        configs = [c for c in (local, one, glob)]
        peer_one = ["//%s:%s__one_level" % (p.path, self.name(p)) for p in g.peers(m) if p is not m]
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
        file_configs = []
        for k, ((is_global, flags), paths) in enumerate(groups.items()):
            sub = Target("source_set", "%s__%s" % (name, "whole" if is_global and not flags else "f%d" % k))
            sub.add("sources", paths)
            # the flags of the files come last, as in ya's command (the own
            # flags of a target would come before those of its configs)
            # GN puts cflags of every config before cflags_cc and cflags_c,
            # and the shared tail is cflags_cc/_c: the flags of C and C++ files
            # go there too, to come after it
            attrs = ["cflags"]
            if all(ext(p.strip('"')) in ("c", "cc", "cpp", "cxx", "C") for p in paths):
                attrs = ["cflags_c", "cflags_cc"]
            fl = Target("config", sub.name + "_flags")
            for f in flags:
                if f.startswith("-D"):
                    fl.add("defines", [gn_string(f[2:])])
                else:
                    for a in attrs:
                        fl.add(a, [gn_string(f)])
            sub.add("configs", [COMPILE_CONFIG] + own + peer_one + [COMPILE_TAIL])
            if flags:
                sub.add("configs", [":" + fl.name])
                file_configs.append(fl)
            sub.add("deps", deps)
            subs.append(sub)
        acts = [self.action(m, n, c) for n, c in self.actions(m)]
        # the generated sources: the actions of the module and those of other
        # modules that make them (copies)
        gen_deps = [":" + x.name for x in acts]
        for t in [main] + subs:
            for s in t.attrs.get("sources", []):
                if s.startswith('"$root_gen_dir/'):
                    own = self.owner[m.platform].get("$(BUILD_ROOT)/" + s[len('"$root_gen_dir/'):-1])
                    if own is not None and not own.startswith("//%s:" % m.path) and own not in gen_deps:
                        gen_deps.append(own)
        for sub in subs:
            sub.add("deps", gen_deps)
        # GLOBAL: public_configs, carried up by the public_deps of the peers
        # (and only by them: the tools of the actions are plain deps);
        # ONE_LEVEL: the module and the modules that peer it directly
        main.add("configs", [COMPILE_CONFIG, ":" + local.name, ":" + one.name] + peer_one + [COMPILE_TAIL])
        main.add("public_configs", [":" + glob.name])
        # the actions are public: the headers they make are included by the
        # modules that depend on this one
        main.add("public_deps", gen_deps)
        main.add("public_deps", deps)
        main.add("deps", [":" + s.name for s in subs])
        plugin = m.vars.get("_AR_PLUGIN", "").strip()
        if main.kind == "static_library" and plugin:
            # AR_PLUGIN(name): a script ya runs on the archive (ar.py)
            main.add("arflags", ['"--ya-ar-plugin=" + rebase_path("//%s/%s", root_build_dir)' % (m.path, plugin)])
        if main.kind == "executable":
            # where ya puts a program: $(BUILD_ROOT)/<dir>/<REALPRJNAME>, the
            # path the commands run it by
            main.attrs["output_dir"] = ['"$root_gen_dir/%s"' % m.path]
            main.attrs["output_name"] = [gn_string(m.name or os.path.basename(m.path))]
            # the order of the archives on the link line, as ya's (link.py)
            # (the first line names the program)
            order = Target("generated_file", name + "__link_order")
            path = '"$target_out_dir/%s.link_order"' % name
            order.attrs["outputs"] = [path]
            files = self.link_plugin_files(m)
            order.attrs["contents"] = [gn_string(d) for d in ["# " + m.path] + self.link_order(m)
                                         + ["%s %s" % kp for kp in files]]
            for _, o in files:
                own = self.owner[m.platform].get(o)
                if own is not None:
                    main.add("deps", [own])
                else:
                    self.no_rule["LD_PLUGIN"] += 1
            main.add("ldflags", ['"--ya-link-order=" + rebase_path(%s, root_build_dir)' % path])
            # the system libraries (-Wl,-lpthread,-lc on linux: the sysroot's
            # glibc has pthread outside libc)
            for v in model.LINK_VARS:
                for f in model.join_flag_args(m.flags.get(v, [])):
                    add_flag(main, "ldflags", f)
            # LINKER_SCRIPT of the program ($LINKER_SCRIPT_VALUE of ld.conf:
            # -T for the global .ld sources): strip_debug.ld of ydbd on linux
            # drops .debug_aranges, whose 32-bit offsets into a .debug_info of
            # more than 4 GiB do not fit (icudt79_dat.rodata.o of yasm)
            for s in m.sources:
                if s.is_global and ext(s.path) == "ld":
                    p = gn_path(s.path)
                    main.add("ldflags", ['"-Wl,-T," + rebase_path(%s, root_build_dir)' % p])
                    main.add("inputs", [p])
            main.add("deps", [":" + order.name])
            acts.append(order)
            # $GENERATE_VCS_C_INFO_NODEP of _LINK_EXE (conf/linkers/ld.conf):
            # vcs_info.py writes $BINDIR/__vcs_version__.c (GetProgramCommitId
            # and the like of library/cpp/svnversion), linked into the program
            vcs = Target("action", name + "__vcs_version")
            vcs.attrs["script"] = [gn_string("//build/scripts/vcs_info.py")]
            src = '"$target_gen_dir/__vcs_version__.c"'
            iface = '"//build/scripts/c_templates/svn_interface.c"'
            vcs.attrs["outputs"] = [src]
            if m.path in self.roots:
                vcs.attrs["inputs"] = ['"$root_gen_dir/vcs.json"', iface]
                vcs.attrs["args"] = ['rebase_path("$root_gen_dir/vcs.json", root_build_dir)',
                                     "rebase_path(%s, root_build_dir)" % src,
                                     "rebase_path(%s, root_build_dir)" % iface]
                vcs.add("deps", [VCS_JSON])
            else:
                # a tool the build runs gets the defaults (no-vcs): with the
                # commit in it every commit would relink protoc and the like,
                # and ninja would run every command of theirs again (ya keeps
                # its outputs by their content, GN actions have no restat)
                vcs.attrs["inputs"] = [iface]
                vcs.attrs["args"] = ['"no-vcs"', '"-"', "rebase_path(%s, root_build_dir)" % src,
                                     "rebase_path(%s, root_build_dir)" % iface]
            main.add("sources", [src])
            main.add("deps", [":" + vcs.name])
            acts.append(vcs)
        out.extend(configs)
        out.extend(file_configs)
        out.append(main)
        out.extend(subs)
        out.extend(acts)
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
        # (__one_level is named by other directories: kept even if empty)
        empty = {":" + n for n, (kind, by) in blocks.items()
                 if kind == "config" and not n.endswith("__one_level")
                 and not any(any(t.attrs.values()) for t in by.values())}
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
    conds = collections.OrderedDict()     # condition -> [(attr, op, [items])]
    for a in attrs:
        if a in ORDERED:
            # the whole value per platform: the order counts (args) or it is
            # one value (script, output_dir)
            groups = collections.OrderedDict()
            for p in platforms:
                if a in by[p].attrs:
                    groups.setdefault(tuple(by[p].attrs[a]), set()).add(p)
            if len(groups) == 1 and len(next(iter(groups.values()))) == len(platforms):
                lines.append(_list(a, "=", list(next(iter(groups))), "  "))
            else:
                if a == "contents":
                    # generated_file wants contents on every platform
                    lines.append(_list(a, "=", [], "  "))
                for val, ps in groups.items():
                    conds.setdefault(platform_cond(ps), []).append((a, "=", list(val)))
            continue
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
            conds.setdefault(platform_cond(ps), []).append((a, "+=", its))
    for c, parts in conds.items():
        lines.append("  if (%s) {\n" % c)
        for a, op, its in parts:
            lines.append(_list(a, op, its, "    "))
        lines.append("  }\n")
    return "".join(lines)


LABEL_ATTRS = {"deps", "public_deps", "configs", "public_configs", "all_dependent_configs"}
SCALARS = {"script", "output_dir", "output_name"}
ORDERED = SCALARS | {"args", "contents", "outputs"}


def _list(attr, op, items, indent):
    if attr in SCALARS:
        return "%s%s %s %s\n" % (indent, attr, op, items[0])
    if attr in LABEL_ATTRS:
        items = [gn_string(i) for i in items]
    # an option and its argument (model.join_flag_args): two strings
    items = [i.replace(model.FLAG_ARG_SEP, '", "') for i in items]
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
    if gen.no_rule:
        print("generated inputs no action makes, by macro: %s" % dict(gen.no_rule.most_common()))
    if gen.no_tool:
        print("tool directories without a program: %s" % dict(gen.no_tool.most_common()))
    if gen.skipped:
        print("sources of no compiled kind, by extension: %s" % dict(gen.skipped.most_common()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
