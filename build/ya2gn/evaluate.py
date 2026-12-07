"""Evaluates a parsed ya.make for one platform: IF branches, variables,
INCLUDE. The result is the flat list of the module's calls with their
arguments expanded, as ymake sees them after its own preprocessing.

A platform is a dict of ymake variables (see PLATFORMS, after
build/ymake_conf.py: os_variables, arch_variables, and the fixed facts of the
toolchain GN builds with: clang, open source, no sanitizer).
"""

import glob as globmod
import os
import re
from dataclasses import dataclass, field

import confeval
import macros
import pyplugins
import toolchain
import yaconf
import yamake


def _os_variables(os_name):
    """build/ymake_conf.py Platform.os_variables (os 'linux' or 'macos')."""
    out = [os_name.upper(), "OS_" + os_name.upper()]
    if os_name == "macos":
        out += ["DARWIN", "OS_DARWIN"]
    return out


def _arch_variables(os_name, arch):
    """build/ymake_conf.py Platform.arch_variables (arch 'x86_64' or 'arm64')."""
    if arch == "x86_64":
        return ["ARCH_X86_64"]
    # arm64 is armv8: ARCH_ARM64 and ARCH_ARM; linux armv8 and macos arm64
    # are also ARCH_AARCH64
    return ["ARCH_ARM64", "ARCH_ARM", "ARCH_AARCH64"]


def _platform(os_name, arch):
    """The variables build/ymake_conf.py emits for a native build on
    `os_name` ('linux' or 'macos') and `arch` ('x86_64' or 'arm64'), and the
    fixed facts of the toolchain GN builds with (clang 20, open source, no
    sanitizer, relwithdebinfo)."""
    compat = "DARWIN" if os_name == "macos" else os_name.upper()
    canon = ("darwin" if os_name == "macos" else os_name) + ("" if arch == "x86_64" else "-" + arch)
    v = {
        "OPENSOURCE": "yes",
        "CLANG": "yes",
        "UNIX": "yes",
        "POSIX": "yes",
        "ARCH_TYPE_64": "yes",
        "SANITIZER_TYPE": "",
        "MUSL": "no",
        # ya make --build relwithdebinfo, as YDB is built (no NDEBUG)
        "BUILD_TYPE": "RELWITHDEBINFO",
        "BT_RELWITHDEBINFO": "yes",
        "_BUILD_RELEASE": "yes",
        "USE_SSE4": "yes" if arch == "x86_64" else "no",
        "PYTHON3": "yes",
        "PYTHON2": "no",
        "_RUST_MODE": "",
        # print_target_settings, print_host_settings, compilers, linkers
        "TARGET_PLATFORM": compat,
        "HOST_PLATFORM": compat,
        "CANONIZED_TARGET_PLATFORM": canon,
        "CANONIZED_HOST_PLATFORM": canon,
        "HARDWARE_ARCH": "64",
        "HARDWARE_TYPE": arch,
        "COMPILER_ID": "CLANG",
        "COMPILER_VERSION": "20",
        "_DEFAULT_LINKER_ID": "lld",
    }
    for name in _os_variables(os_name) + _arch_variables(os_name, arch):
        v[name] = "yes"
        v["HOST_" + name] = "yes"
    return v


PLATFORMS = {
    "linux-x86_64": _platform("linux", "x86_64"),
    "linux-aarch64": _platform("linux", "arm64"),
    "darwin-x86_64": _platform("macos", "x86_64"),
    "darwin-arm64": _platform("macos", "arm64"),
}

# the compiler and linker part of ymake_conf.py, after the core conf
TOOLCHAINS = {
    "linux-x86_64": toolchain.items("linux", "x86_64"),
    "linux-aarch64": toolchain.items("linux", "arm64"),
    "darwin-x86_64": toolchain.items("macos", "x86_64"),
    "darwin-arm64": toolchain.items("macos", "arm64"),
}

# the ya.conf files ya reads in the source tree, in the order it reads them;
# their [flags] tables are `ya make -DNAME=VALUE`
YA_CONFS = ("build/internal/ya.conf", "ya.conf")


def _ya_conf_flags(path):
    """The [flags] table of the ya.conf (TOML) at `path`: name -> value."""
    out = {}
    table = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("["):
                table = line.split("]", 1)[0].strip("[ ")
                continue
            if table != "flags" or "=" not in line:
                continue
            name, value = (s.strip() for s in line.split("=", 1))
            m = re.match(r"""^("([^"]*)"|'([^']*)'|([^#\s]*))""", value)
            out[name] = next(g for g in m.groups()[1:] if g is not None)
    return out


def overrides(root):
    """The -D flags of the build: [flags] of the ya.conf files of `root`
    (YDB: OPENSOURCE, USE_PREBUILT_TOOLS=no -- the open source tree has no
    build/prebuilt --, USE_ICONV/USE_IDN/USE_AIO=static, CFLAGS...)."""
    out = {}
    for rel in YA_CONFS:
        path = os.path.join(root, rel)
        if os.path.exists(path):
            out.update(_ya_conf_flags(path))
    # the flags variables of [flags] (ymake_conf.py makes them USER_CFLAGS...,
    # userify_presets) do not reach the target platform: in the ya graph of
    # ydbd on darwin-arm64 CFLAGS = "-fno-omit-frame-pointer
    # -Wno-unknown-argument" of build/internal/ya.conf is in every compile of
    # the host platform and in none of the target, while USE_IDN=static of the
    # same table is (libidn/static). How ya drops them is not known here;
    # this follows the graph
    for key in ("CFLAGS", "CXXFLAGS", "CONLYFLAGS", "LDFLAGS", "USER_CFLAGS", "USER_CXXFLAGS",
                "USER_CONLYFLAGS"):
        out.pop(key, None)
    out.setdefault("USE_PREBUILT_TOOLS", "no")
    # ya builds the target platform without PIC (-DFORCE_NO_PIC=yes unless
    # --pic; only its host tools are PIC): objects are x.o, not x.pic.o
    out.setdefault("FORCE_NO_PIC", "yes")
    return out


def _plugin_linker_script(args, ev=None, scope=None):
    """LINKER_SCRIPT of build/plugins/linker_script.py: the scripts are
    global sources ($LINKER_SCRIPT_VALUE of ld.conf passes them with -T)."""
    return [("SRCS", ["GLOBAL", a]) for a in args if a.endswith((".ld", ".ld.in"))]


def _plugin_copy(args, ev=None, scope=None):
    """COPY of build/plugins/cp.py: COPY_FILE of each file."""
    words = " ".join(args).split()
    single = {"RESULT": "", "FROM": "", "DESTINATION": ""}
    flags = {"KEEP_DIR_STRUCT": False, "AUTO": False, "WITH_CONTEXT": False}
    output_includes = []
    files = []
    i = 0
    current = None
    while i < len(words):
        w = words[i]
        if w in single:
            single[w] = words[i + 1] if i + 1 < len(words) else ""
            i += 2
            current = None
            continue
        if w in flags:
            flags[w] = True
            current = None
        elif w == "OUTPUT_INCLUDES":
            current = output_includes
        elif current is not None:
            current.append(w)
        else:
            files.append(w)
        i += 1
    out = []
    targets = []
    for source in files:
        parts = source.split("/")
        rel = "/".join(parts[:-1]) if flags["KEEP_DIR_STRUCT"] else ""
        src = os.path.join(single["FROM"], rel, parts[-1])
        dst = os.path.join(single["DESTINATION"], rel, parts[-1])
        targets.append(dst)
        out.append(("COPY_FILE", ([] if flags["WITH_CONTEXT"] else ["TEXT"]) + [src, dst]
                    + ["OUTPUT_INCLUDES"] + output_includes
                    + (["OUTPUT_INCLUDES", src] if flags["WITH_CONTEXT"] else [])
                    + (["AUTO"] if flags["AUTO"] else [])))
    if single["RESULT"]:
        out.append(("SET", [single["RESULT"]] + targets))
    return out


def _plugin_resource_files(args, ev=None, scope=None):
    """RESOURCE_FILES of build/plugins/res.py: RESOURCE(DONT_PARSE [DONT_COMPRESS]
    path resfs/file/KEY - resfs/src/resfs/file/KEY=PATH-FROM-ROOT ...). The
    path from the root is left as ${rootrel;input:"path"}: the model finds
    the file."""
    res = []
    if args:
        res.append("DONT_PARSE")
    if "DONT_COMPRESS" in args:
        res.append("DONT_COMPRESS")
    prefix, strip, dest = "", None, None
    it = iter(args)
    for a in it:
        if a == "DONT_COMPRESS":
            continue
        if a == "PREFIX":
            prefix, dest = next(it, ""), None
        elif a == "DEST":
            dest, prefix = next(it, ""), None
        elif a == "STRIP":
            strip = next(it, "")
        else:
            rel = a[len(strip):] if strip and a.startswith(strip) else a
            key = "resfs/file/" + (dest or ((prefix or "") + rel))
            if key in res:
                continue
            res += ["-", 'resfs/src/%s=${rootrel;input:"%s"}' % (key, a), a, key]
    return [("RESOURCE", res)]


def _plugin_llvm_bc(args, ev, scope):
    """LLVM_BC of build/plugins/llvm_bc.py: each file compiled to bitcode,
    linked, optimized, then a resource (or machine code)."""
    opts = {"SYMBOLS": [], "NAME": [""], "SUFFIX": [""]}
    flags = {"GENERATE_MACHINE_CODE": False, "NO_COMPILE": False}
    files = []
    cur = None
    for a in args:
        if a in opts:
            cur = a
            if a != "SYMBOLS":
                opts[a] = []
        elif a in flags:
            flags[a] = True
            cur = None
        elif cur is not None:
            opts[cur].append(a)
            if cur != "SYMBOLS":
                cur = None
        else:
            files.append(a)
    name = "".join(opts["NAME"])
    obj_suf = "".join(opts["SUFFIX"]) or ev.lookup("OBJ_SUF", scope) or ""
    merged = name + "_merged" + obj_suf + ".bc"
    out_bc = name + "_optimized" + obj_suf + ".bc"
    moddir = scope.builtin["MODDIR"]
    calls, bcs = [], []
    for x in files:
        # rootrel_arc_src of _common.py: a file not in the module directory
        # stays as written (ya graph: $(BUILD_ROOT)/yt_codec_bc.cpp.16.bc)
        rel = pyplugins.rootrel_arc_src(x, pyplugins._Unit(ev, scope))
        bc = "$(BUILD_ROOT)/" + rel + obj_suf + ".bc"
        if not flags["NO_COMPILE"]:
            macro = ("LLVM_COMPILE_C" if x.endswith(".c") else
                     "LLVM_COMPILE_LL" if x.endswith(".ll") else "LLVM_COMPILE_CXX")
            calls.append((macro, [rel, bc]))
        bcs.append(bc)
    calls.append(("LLVM_LINK", [merged] + bcs))
    passes = ["default<O2>", "globalopt", "globaldce"]
    opt = []
    if opts["SYMBOLS"]:
        passes.append("internalize")
        opt.append("-internalize-public-api-list=" + "#".join(opts["SYMBOLS"]))
    opt.append("'-passes=\"%s\"'" % ",".join(passes))
    calls.append(("LLVM_OPT", [merged, out_bc] + opt))
    if flags["GENERATE_MACHINE_CODE"]:
        calls.append(("LLVM_LLC", [out_bc, "-O2"]))
    else:
        calls.append(("RESOURCE", [out_bc, "/llvm_bc/" + name]))
    return calls


# macros of build/plugins (Python in ymake), reimplemented: name -> function
# of the arguments giving the calls it makes
PLUGINS = {
    **pyplugins.PLUGINS,
    "COPY": _plugin_copy,
    "LINKER_SCRIPT": _plugin_linker_script,
    "RESOURCE_FILES": _plugin_resource_files,
    "LLVM_BC": _plugin_llvm_bc,
}

# extensions SRCS compiles directly (no _SRC command evaluated for them).
# Not .asm: its _SRC runs the assembler of the conf (yasm on x86_64), and
# the toolchain of GN has none
COMPILED_EXTS = {"c", "cc", "cpp", "cxx", "C", "m", "mm", "S", "s", "h", "hh",
                 "hpp", "hxx", "H", "inc", "ipp", "def", "auxcpp", "sfdl"}

# the calls whose conf macro is not expanded: the module model implements
# them itself (SRCS: GLOBAL marks the next file, the extension selects _SRC)
LEAVES = {"SRCS"}

# the condition variables a platform does not set are false; these are the
# names known to mean something else in conditions
_FALSY = ("", "no", "false", "0", "off")


class EvalError(Exception):
    pass


@dataclass
class ECall:
    name: str
    args: list          # [str], expanded; quoted arguments lose the quotes
    path: str           # the file of the call (ya.make or an INCLUDEd one)
    line: int
    via: tuple = ()     # the conf macros this call is in the body of, outermost first
    op: str = ""        # an assignment in a macro body: '=' or '+=' (name is the variable)
    expanded: bool = False  # the body of the conf macro of this name was evaluated
    frame: dict = None  # a property (.CMD...): the bound macro parameters


@dataclass
class Evaluated:
    path: str                       # the ya.make, relative to the root
    platform: str
    calls: list = field(default_factory=list)
    vars: dict = field(default_factory=dict)
    unknown: set = field(default_factory=set)   # variables read but never set
    module: str = ""                # the conf module (a variant for a multimodule)
    module_args: list = field(default_factory=list)
    multimodule: str = ""           # the multimodule of the ya.make, if any
    variants: list = field(default_factory=list)    # its variants
    props: dict = field(default_factory=dict)  # .NAME of the module chain -> [value], base first


_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")

_self_ref_cache = {}


def _self_ref(name):
    r = _self_ref_cache.get(name)
    if r is None:
        r = re.compile(r"\$\{%s\}|\$%s(?![A-Za-z0-9_])" % (name, name))
        _self_ref_cache[name] = r
    return r


# assignments and their conditions (shared with the conf)
_Op = confeval.Op
_Cond = confeval.Cond


class Evaluator:
    def __init__(self, root, platform, parse_cache=None, conf=None):
        """`conf` (confeval.Conf for the same platform) gives the global
        variables of the ymake configuration; without it only the platform
        variables are known."""
        self.root = root
        self.platform_name = platform
        self.platform = PLATFORMS[platform]
        self.cache = parse_cache if parse_cache is not None else {}
        self.conf = conf

    def base(self, name, scope=None, stack=()):
        """A variable of the configuration or the platform, or None. A conf
        variable assigned under when/select is evaluated in the module
        (`scope`): its conditions read the module's variables."""
        if self.conf is not None:
            if name in self.conf.conditional and scope is not None:
                if name in stack:
                    return ""
                sub = stack + (name,)
                return self.expand(self.conf_raw(name, scope, sub), scope, sub)
            return self.conf.value(name) if self.conf.is_set(name) else None
        return self.platform.get(name)

    def conf_raw(self, name, scope, stack=()):
        """The conf value of `name` in the module, not expanded: the conf
        assignments whose conditions hold there."""
        if self.conf is None:
            return self.platform.get(name, "")
        if name not in self.conf.conditional:
            return self.conf.raw.get(name, "")
        cached = scope.conf_cache.get(name)
        if cached is not None and cached[0] == scope.gen:
            return cached[1]
        # as ymake orders them (the ya graph: CFLAGS of the target is the
        # unconditional +=, then the -DCFLAGS value, then the += under when):
        # the assignments without conditions, the -D value, then those
        # under conditions that hold, each in the order of the conf
        overridden = name in self.conf.overrides
        val = "" if overridden else self.conf.platform.get(name, "")
        ops = self.conf.ops.get(name, ())
        plain = [op for op in ops if not op.conds]
        under = [op for op in ops if op.conds]
        if overridden:
            plain = plain + [_Op("+=", self.conf.overrides[name], ())]
        for op in plain + under:
            if op.conds and not self.conds_hold(op.conds, scope, stack + (name,)):
                continue
            if op.op == "+=":
                val = (val + " " + op.raw).strip() if val else op.raw
            else:
                val = _self_ref(name).sub(lambda m, v=val: v, op.raw)
        if len(stack) <= 1:
            scope.conf_cache[name] = (scope.gen, val)
        return val

    # -- files ----------------------------------------------------------

    def parsed(self, rel):
        f = self.cache.get(rel)
        if f is None:
            f = yamake.parse_file(os.path.join(self.root, rel), rel)
            self.cache[rel] = f
        return f

    # -- variables ------------------------------------------------------

    def expand(self, text, scope, stack=()):
        def sub(m):
            name = m.group(1) or m.group(2)
            if name in scope.vars:
                return self.var_value(name, scope, stack)
            # the paths ymake gives the module come before the conf defaults
            if name in scope.builtin:
                return scope.builtin[name]
            got = self.base(name, scope, stack)
            if got is not None:
                return got
            if not stack:
                scope.unknown.add(name)
            return m.group(0)
        return _VAR_RE.sub(sub, text)

    def var_value(self, name, scope, stack=()):
        """A module variable, expanded. A variable is the list of its
        assignments (_Op); they are applied when it is read, as ymake does:
        a value set in a conf body is kept as written, and an assignment under
        `when` or `select` counts if its conditions hold at the time of
        reading."""
        if name in stack:
            return ""
        stack = stack + (name,)
        val = self.conf_raw(name, scope, stack)
        for op in scope.vars[name]:
            if op.conds and not self.conds_hold(op.conds, scope, stack):
                continue
            if op.op == "+=":
                val = (val + " " + op.raw).strip() if val else op.raw
            else:
                val = _self_ref(name).sub(lambda m, v=val: v, op.raw)
        return self.expand(val, scope, stack)

    def var_raw(self, name, scope):
        """A module variable with its assignments applied, not expanded."""
        val = self.conf_raw(name, scope, (name,))
        for op in scope.vars.get(name, ()):
            if op.conds and not self.conds_hold(op.conds, scope, (name,)):
                continue
            if op.op == "+=":
                val = (val + " " + op.raw).strip() if val else op.raw
            else:
                val = _self_ref(name).sub(lambda m, v=val: v, op.raw)
        return val

    def lookup(self, name, scope):
        if name in scope.vars:
            return self.var_value(name, scope)
        if name in scope.builtin:
            return scope.builtin[name]
        return self.base(name, scope)

    def assign(self, scope, name, op, raw, conds=()):
        scope.gen += 1
        ops = scope.vars.setdefault(name, [])
        if op == "=" and not conds:
            del ops[:]
            # the previous value of X = $X ... is resolved now
            if _self_ref(name).search(raw):
                raw = _self_ref(name).sub(lambda m: self.lookup(name, scope) or "", raw)
        ops.append(_Op(op, raw, conds))

    def conds_hold(self, conds, scope, stack=()):
        for c in conds:
            lookup = self.frame_lookup(c.frame, scope, stack)
            if c.kind == "when":
                def ex(v, lookup=lookup):
                    if v[0] == "var":
                        return " ".join(lookup(v[1]) or [])
                    return macros.expand(v[1], lookup)
                if confeval.eval_cond(confeval.parse_cond(c.text), ex) != c.expect:
                    return False
            else:
                got = macros.expand(c.text, lookup)
                if c.labels is None:
                    if got in c.all_labels:
                        return False
                elif got not in c.labels:
                    return False
        return True

    # -- conditions -----------------------------------------------------

    def value(self, v, scope):
        """A value of a comparison: a quoted string or a ${...} reference is
        text, a bare word is the value of the variable of that name (ymake:
        `IF (SANITIZER_TYPE == "thread")`); an unset variable is ''."""
        if v.quoted or "$" in v.text:
            return self.expand(v.text, scope)
        got = self.lookup(v.text, scope)
        if got is None:
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v.text):
                return ""
            return v.text
        return got

    def truth(self, cond, scope):
        if isinstance(cond, yamake.Or):
            return any(self.truth(c, scope) for c in cond.items)
        if isinstance(cond, yamake.And):
            return all(self.truth(c, scope) for c in cond.items)
        if isinstance(cond, yamake.Not):
            return not self.truth(cond.expr, scope)
        if isinstance(cond, yamake.Defined):
            return self.lookup(cond.name, scope) is not None
        if isinstance(cond, yamake.Compare):
            lhs = self.value(cond.lhs, scope)
            rhs = self.value(cond.rhs, scope) if cond.rhs.quoted or "$" in cond.rhs.text \
                else cond.rhs.text
            op = cond.op
            if op in ("==", "STREQUAL"):
                return lhs == rhs
            if op == "!=":
                return lhs != rhs
            if op == "MATCHES":
                return re.search(rhs, lhs) is not None
            return self._order(op, lhs, rhs)
        if isinstance(cond, yamake.Value):
            if cond.quoted:
                return self.expand(cond.text, scope).lower() not in _FALSY
            if "$" in cond.text:
                return self.expand(cond.text, scope).lower() not in _FALSY
            got = self.lookup(cond.text, scope)
            if got is None:
                scope.cond_unset.add(cond.text)
                return False
            return got.lower() not in _FALSY
        raise EvalError("unknown condition node %r" % (cond,))

    @staticmethod
    def _order(op, lhs, rhs):
        def key(s):
            try:
                return (0, float(s))
            except ValueError:
                return (1, tuple(int(p) if p.isdigit() else p for p in re.split(r"[.]", s)))
        a, b = key(lhs), key(rhs)
        if a[0] != b[0]:
            return False
        if op in ("<", "LESS", "VERSION_LESS"):
            return a < b
        if op == "<=":
            return a <= b
        if op in (">", "GREATER", "VERSION_GREATER"):
            return a > b
        if op == ">=":
            return a >= b
        raise EvalError("unknown operator %s" % op)

    # -- statements -----------------------------------------------------

    def run(self, rel, variant=None):
        """Evaluates the ya.make `rel` (relative to the root); `variant` is
        the submodule to evaluate if its module is a multimodule (without it
        the module body of a multimodule is not evaluated)."""
        scope = _Scope(rel, self)
        scope.variant = variant
        self.block(self.parsed(rel).body, rel, scope)
        self.module_end(rel, 0, scope)
        values = {n: self.var_value(n, scope) for n in scope.vars}
        ev = Evaluated(rel, self.platform_name, scope.calls, values, scope.unknown,
                       scope.module, scope.module_args, scope.multimodule, scope.variants,
                       scope.props)
        ev.cond_unset = scope.cond_unset
        ev.scope = scope            # for the commands (cmdeval) after the run
        ev.evaluator = self
        return ev

    def run_all(self, rel):
        """[Evaluated]: one, or one per variant of a multimodule."""
        first = self.run(rel)
        if not first.multimodule:
            return [first]
        return [self.run(rel, v) for v in first.variants]

    def block(self, body, path, scope):
        for st in body:
            if isinstance(st, yamake.If):
                for cond, sub in st.branches:
                    if self.truth(cond, scope):
                        self.block(sub, path, scope)
                        break
                else:
                    self.block(st.orelse, path, scope)
                continue
            self.call(st, path, scope)

    def call(self, st, path, scope):
        # an unquoted argument whose variables give several words is several
        # arguments (OUT_NOAUTO ${parser_sources})
        args = []
        for a in st.args:
            text = self.expand(unescape_arg(a.text, a.quoted), scope)
            if a.quoted or "$" not in a.text:
                args.append(text)
            else:
                args.extend(text.split())
        name = st.name
        if scope.module:
            # a module renames (.ALIASES=SRCS=GLOBAL_SRCS) or drops (.IGNORED)
            # macros of its ya.make; an alias is taken before .IGNORED
            # (YQL_UDF_STATIC: PEERDIR is both, the peers are collected)
            aliases = self.module_list(scope, ".ALIASES")
            alias = dict(a.split("=", 1) for a in aliases if "=" in a)
            if name in alias:
                name = alias[name]
            elif name in self.module_list(scope, ".IGNORED"):
                scope.calls.append(ECall(name, args, path, st.line, (".IGNORED",), expanded=True))
                return
        self.invoke(name, args, path, st.line, scope, ())

    def glob(self, args, scope):
        """The files of _GLOB patterns, relative to the module directory
        (** crosses directories), as absolute paths."""
        moddir = os.path.join(self.root, scope.builtin["MODDIR"])
        pats, excl, cur = [], [], None
        cur = pats
        for a in args:
            if a == "EXCLUDE":
                cur = excl
            elif a == "RESTRICTIONS":
                break
            else:
                cur.append(a)
        found = set()
        for p in pats:
            full = p if os.path.isabs(p) else os.path.join(moddir, p)
            found.update(f for f in globmod.glob(full, recursive=True) if os.path.isfile(f))
        for p in excl:
            full = p if os.path.isabs(p) else os.path.join(moddir, p)
            found -= set(globmod.glob(full, recursive=True))
        return sorted(os.path.normpath(f) for f in found)

    def module_list(self, scope, prop):
        """The words of a module property over its chain (.ALIASES, .IGNORED)."""
        out = []
        for v in scope.props.get(prop, ()):
            out.extend(v.split())
        return out

    def invoke(self, name, args, path, line, scope, via):
        if name == "INCLUDE":
            for a in args:
                self.include(a, path, scope)
            return
        if name == "SET":
            if args:
                self.assign(scope, args[0], "=", " ".join(args[1:]))
        elif name == "SET_APPEND":
            if args:
                self.assign(scope, args[0], "+=", " ".join(args[1:]))
        elif name == "SET_APPEND_WITH_GLOBAL":
            # X gets all the values, X_GLOBAL those marked GLOBAL (it marks
            # the next value)
            if args:
                mine, glob, mark = [], [], False
                for a in args[1:]:
                    if a == "GLOBAL":
                        mark = True
                        continue
                    mine.append(a)
                    if mark:
                        glob.append(a)
                    mark = False
                self.assign(scope, args[0], "+=", " ".join(mine))
                if glob:
                    self.assign(scope, args[0] + "_GLOBAL", "+=", " ".join(glob))
        elif name == "_GLOB":
            # _GLOB(VAR patterns... [EXCLUDE patterns...] [RESTRICTIONS ...]),
            # built into ymake: VAR gets the matching files (absolute, sorted)
            if args:
                self.assign(scope, args[0], "=", " ".join(self.glob(args[1:], scope)))
        elif name == "DEFAULT":
            if args and self.lookup(args[0], scope) is None:
                self.assign(scope, args[0], "=", " ".join(args[1:]))
        elif name == "ENABLE":
            for a in args:
                self.assign(scope, a, "=", "yes")
        elif name == "DISABLE":
            for a in args:
                self.assign(scope, a, "=", "no")
        ec = ECall(name, args, path, line, via)
        scope.calls.append(ec)
        plugin = PLUGINS.get(name)
        if (plugin is not None and self.conf is not None and via and via[0] in self.conf.modules
                and not scope.epilogue_done):
            # a plugin called by a module body runs at the end of the module:
            # it reads what the ya.make sets (_REGISTER_NO_CHECK_IMPORTS of
            # _BASE_UNIT and NO_CHECK_IMPORTS(...) in the ya.make)
            scope.calls.pop()
            scope.late_plugins.append((name, args, path, line, via))
            return
        if plugin is not None and self.conf is not None:
            ec.expanded = True
            # a macro with a conf body too (PY_SRCS: DEFAULT(MODULE_TAG PY3) and
            # peer policies): the body first, then the plugin
            m = self.pick(name, args) if name in self.conf.macros else None
            if m is not None and m.body:
                frame = macros.bind(macros.parse_params(m.params), args)
                self.macro_body(m.body, frame, path, line, scope, via + (name,))
            for sub_name, sub_args in plugin(args, self, scope):
                self.invoke(sub_name, sub_args, path, line, scope, via + (name,))
            return
        if name == "SRCS" and self.conf is not None and not ec.op:
            # each file of a generating kind goes through _SRC(ext file): its
            # specialization gives the command (proto, rl6, in...) with its
            # .PEERDIR; plain compilations are left to the model
            for a in args:
                ext = a.rsplit(".", 1)[1] if "." in os.path.basename(a) else ""
                if a != "GLOBAL" and ext and ext not in COMPILED_EXTS and "$" not in a:
                    self.invoke("_SRC", [ext, a], path, line, scope, via + ("SRCS",))
        if name == "END":
            self.module_end(path, line, scope)
        if self.conf is not None and name not in self.conf.macros and (
                name in self.conf.multimodules
                or (name in self.conf.modules and name not in self.conf.submodules)):
            self.module_start(name, args, path, line, scope, ec)
        elif self.conf is not None and name not in LEAVES and name in self.conf.macros:
            m = self.pick(name, args)
            if m is not None and m.body:
                if len(via) >= 40 or name in via:
                    raise EvalError("%s:%d: macro recursion %s" % (path, line, " > ".join(via + (name,))))
                ec.expanded = True
                frame = macros.bind(macros.parse_params(m.params), args)
                self.macro_body(m.body, frame, path, line, scope, via + (name,))

    # -- conf modules ---------------------------------------------------

    def module_start(self, name, args, path, line, scope, ec):
        """A module call (LIBRARY(), PROGRAM(name)...): the bodies of the
        module and its bases, the base first. Properties (.CMD, .GLOBAL,
        .NODE_TYPE...) are collected; what is under `when` and `select`
        counts as it is read (assignments) or at END() (calls), because the
        conditions read what the ya.make sets after the module call
        (ALLOCATOR, PEERDIRs...)."""
        if scope.module:
            raise EvalError("%s:%d: second module %s after %s" % (path, line, name, scope.module))
        if name in self.conf.multimodules:
            scope.multimodule = name
            scope.variants = [m.name for m in self.conf.multimodules[name].body
                              if isinstance(m, yaconf.Module)]
            if scope.variant is None:
                return
            if scope.variant not in scope.variants:
                raise EvalError("%s: %s is not a variant of %s" % (path, scope.variant, name))
            name = scope.variant
        scope.module = name
        scope.module_args = list(args)
        ec.expanded = True
        if scope.multimodule:
            # ymake tags a variant by its name; the bodies may change it
            # (proto.conf: "Keep MODULE_TAG=CPP_PROTO while parsing ya.make")
            self.assign(scope, "MODULE_TAG", "=", name)
        chain = self.conf.module_chain(name, scope.multimodule)
        for m in chain:
            for it in m.body:
                if isinstance(it, yaconf.Assign) and it.name.startswith("."):
                    scope.props.setdefault(it.name, []).append(it.value)
        self.module_names(name, args, scope)
        for m in chain:
            for it in m.body:
                if not (isinstance(it, yaconf.Assign) and it.name.startswith(".")):
                    self.macro_body([it], {}, path, line, scope, (m.name,))

    def module_names(self, name, args, scope):
        """The variables ymake itself gives a module: REALPRJNAME (the name
        from the arguments, else by .DEFAULT_NAME_GENERATOR of the module
        chain) and UNITTEST_DIR (UNITTEST_FOR(path))."""
        parser = (scope.props.get(".ARGS_PARSER") or ["Base"])[-1]
        gen = (scope.props.get(".DEFAULT_NAME_GENERATOR") or ["DirName"])[-1]
        moddir = scope.builtin["MODDIR"]
        parts = [p for p in moddir.split("/") if p]
        if args and parser in ("Base", "DLL") and name != "UNITTEST_FOR":
            realname = args[0]
        elif gen == "FullPath":
            realname = "-".join(parts)
        elif gen == "TwoDirNames":
            realname = "-".join(parts[-2:])
        elif gen == "ThreeDirNames":
            realname = "-".join(parts[-3:])
        else:
            realname = parts[-1] if parts else ""
        self.assign(scope, "REALPRJNAME", "=", realname)
        if name == "UNITTEST_FOR" and args:
            self.assign(scope, "UNITTEST_DIR", "=", args[0])

    def module_end(self, path, line, scope):
        """END() or the end of the file: the conditional calls whose
        conditions hold now are made, and the conditional assignments that
        count are reported as calls."""
        if scope.module and not scope.epilogue_done:
            # .EPILOGUE: a macro the module calls at its end
            scope.epilogue_done = True
            late, scope.late_plugins = scope.late_plugins, []
            for name, args, cpath, cline, via in late:
                self.invoke(name, args, cpath, cline, scope, via)
            for name in (scope.props.get(".EPILOGUE") or [""])[-1].split():
                self.invoke(name, [], path, line, scope, (".EPILOGUE",))
        while scope.deferred or scope.cond_assigns:
            deferred, scope.deferred = scope.deferred, []
            for it, frame, conds, cpath, cline, via in deferred:
                if self.conds_hold(conds, scope):
                    self.invoke(it.name, self.frame_args(it.args, frame, scope), cpath, cline,
                                scope, via)
            assigns, scope.cond_assigns = scope.cond_assigns, []
            for name, op, raw, conds, frame, cpath, cline, via in assigns:
                if self.conds_hold(conds, scope):
                    text = macros.expand(raw, self.frame_lookup(frame, scope), None,
                                         self.inline_call(scope))
                    scope.calls.append(ECall(name, text.split(), cpath, cline, via, op))

    # -- conf macros ----------------------------------------------------

    def pick(self, name, args):
        """The definition of the conf macro `name` for these arguments: the
        specialization for the first argument, else the generic one."""
        generic = None
        for m in self.conf.macros[name]:
            lit = macros.literal(macros.parse_params(m.params))
            if lit is None:
                generic = m
            elif args and args[0] == lit:
                return m
        return generic

    def frame_lookup(self, frame, scope, stack=()):
        def lookup(name):
            if name in frame:
                return frame[name]
            if name in scope.vars:
                return self.var_value(name, scope, stack).split()
            if name in scope.builtin:
                return [scope.builtin[name]]
            got = self.base(name, scope, stack)
            if got is not None:
                return got.split()
            return None
        return lookup

    def inline_call(self, scope, depth=0):
        """The callback for $MACRO(args) in a macro body: the .CMD of the
        macro with its parameters bound, or None if MACRO is not a macro."""
        def call(name, argtext):
            if depth > 20 or name not in self.conf.macros:
                return None
            args = argtext.split()
            m = self.pick(name, args)
            if m is None:
                return None
            cmd = next((it.value for it in m.body
                        if isinstance(it, yaconf.Assign) and it.name == ".CMD"), None)
            if cmd is None:
                return ""
            frame = macros.bind(macros.parse_params(m.params), args)
            return macros.expand(cmd, self.frame_lookup(frame, scope), None,
                                 self.inline_call(scope, depth + 1), frame)
        return call

    def frame_args(self, values, frame, scope):
        """Call arguments in a macro body: expanded, unquoted ones split at
        whitespace (a list parameter becomes several arguments)."""
        lookup = self.frame_lookup(frame, scope)
        out = []
        for v in values:
            # parameters inside an escaped reference are substituted now
            # (SET_APPEND(CPP_PROTO_OUTS \${norel;output;suf=$Suf;nopath;noext:File}))
            text = macros.expand(v.text, lookup, scope.unknown, self.inline_call(scope), params=frame)
            if v.quoted:
                out.append(text)
            else:
                out.extend(text.split())
        return out

    def macro_body(self, items, frame, path, line, scope, via, conds=()):
        """The items of a macro or module body. Under `when` and `select`
        (`conds` not empty) nothing is decided now: assignments become
        conditional and calls wait for END()."""
        lookup = self.frame_lookup(frame, scope)
        for it in items:
            if isinstance(it, yaconf.ConfCall):
                if conds:
                    scope.deferred.append((it, frame, conds, path, line, via))
                else:
                    self.invoke(it.name, self.frame_args(it.args, frame, scope), path, line,
                                scope, via)
            elif isinstance(it, yaconf.Assign):
                # kept as written but for the macro parameters
                raw = macros.expand(it.value, lambda n: frame.get(n), params=frame, literals=False)
                if it.name.startswith("."):
                    # a property (.CMD, .SEM, .PEERDIR...): as written, with
                    # the parameters apart (the modifiers of a reference say
                    # which values are inputs and outputs)
                    scope.calls.append(ECall(it.name, [it.value], path, line, via, it.op,
                                             frame=frame))
                    continue
                self.assign(scope, it.name, it.op, raw, conds)
                if conds:
                    scope.cond_assigns.append((it.name, it.op, raw, conds, frame, path, line, via))
                else:
                    text = macros.expand(raw, lookup, None, self.inline_call(scope))
                    scope.calls.append(ECall(it.name, text.split(), path, line, via, it.op))
            elif isinstance(it, yaconf.When):
                prior = ()
                for cond, body in it.branches:
                    self.macro_body(body, frame, path, line, scope, via,
                                    conds + prior + (_Cond("when", cond, frame),))
                    prior += (_Cond("when", cond, frame, expect=False),)
                self.macro_body(it.otherwise, frame, path, line, scope, via, conds + prior)
            elif isinstance(it, yaconf.Select):
                every = tuple(l for labels, _ in it.cases for l in labels if l != "default")
                for labels, body in it.cases:
                    own = None if "default" in labels else tuple(labels)
                    self.macro_body(body, frame, path, line, scope, via,
                                    conds + (_Cond("select", it.expr, frame, labels=own,
                                                   all_labels=every),))
            elif isinstance(it, yaconf.Foreach):
                for word in macros.expand(it.items, lookup).split():
                    sub = dict(frame)
                    sub[it.var] = [word]
                    self.macro_body(it.body, sub, path, line, scope, via, conds)
            else:
                raise EvalError("%s:%d: %s in the body of %s" % (path, line, type(it).__name__, via[-1]))

    def include(self, arg, path, scope):
        if arg.startswith("/"):
            if not arg.startswith(self.root.rstrip("/") + "/"):
                raise EvalError("%s: INCLUDE outside the tree: %s" % (path, arg))
            rel = os.path.relpath(arg, self.root)
        else:
            rel = os.path.normpath(os.path.join(os.path.dirname(path), arg))
        if "$" in rel:
            raise EvalError("%s: INCLUDE of an unexpanded path: %s" % (path, arg))
        if rel in scope.including:
            raise EvalError("%s: recursive INCLUDE of %s" % (path, rel))
        scope.including.append(rel)
        try:
            self.block(self.parsed(rel).body, rel, scope)
        finally:
            scope.including.pop()


def unescape_arg(text, quoted):
    """An argument as ymake reads it: quoted parts lose their quotes;
    backslash-quote and backslash-backslash give the character. Commands
    unescape once more (model.split_flags): in
    yql/essentials/sql/v1/lexer/regex the CFLAGS value written as
    quote, three backslashes, quote, ${V}... gives -DX="value" in argv."""
    if "\\" not in text and '"' not in text:
        return text
    out = []
    i = 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text) and text[i + 1] in '"\\':
            out.append(text[i + 1])
            i += 2
            continue
        if c == '"' and not quoted:
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


class _Scope:
    def __init__(self, rel, ev):
        self.vars = {}
        self.calls = []
        self.unknown = set()
        self.cond_unset = set()
        self.including = [rel]
        self.variant = None
        self.module = ""
        self.module_args = []
        self.multimodule = ""
        self.variants = []
        self.props = {}
        self.deferred = []          # conditional calls, made at END()
        self.cond_assigns = []      # conditional assignments, reported at END()
        self.gen = 0                # changes with every assignment
        self.epilogue_done = False
        self.late_plugins = []      # plugin calls of module bodies, made at the end
        self.conf_cache = {}        # name -> (gen, conf value in the module)
        moddir = os.path.dirname(rel)
        root = ev.root.rstrip("/")
        # the paths ymake gives every module
        self.builtin = {
            "ARCADIA_ROOT": root,
            "CURDIR": root + "/" + moddir if moddir else root,
            "MODDIR": moddir,
            "ARCADIA_BUILD_ROOT": "$(BUILD_ROOT)",
            "BINDIR": "$(BUILD_ROOT)/" + moddir if moddir else "$(BUILD_ROOT)",
        }
