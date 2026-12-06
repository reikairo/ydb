"""Evaluates a parsed ya.make for one platform: IF branches, variables,
INCLUDE. The result is the flat list of the module's calls with their
arguments expanded, as ymake sees them after its own preprocessing.

A platform is a dict of ymake variables (see PLATFORMS, after
build/ymake_conf.py: os_variables, arch_variables, and the fixed facts of the
toolchain GN builds with: clang, open source, no sanitizer).
"""

import os
import re
from dataclasses import dataclass, field

import confeval
import macros
import yaconf
import yamake


def _platform(os_name, arch):
    v = {
        "OPENSOURCE": "yes",
        "CLANG": "yes",
        "UNIX": "yes",
        "POSIX": "yes",
        "ARCH_TYPE_64": "yes",
        "SANITIZER_TYPE": "",
        "MUSL": "no",
        "BUILD_TYPE": "RELEASE",
        "USE_SSE4": "yes" if arch == "x86_64" else "no",
        "PYTHON3": "yes",
        "PYTHON2": "no",
        "HOST_OS_" + os_name.upper(): "yes",
        "_RUST_MODE": "",
        # build/ymake_conf.py print_target_settings, compilers, linkers
        "TARGET_PLATFORM": os_name.upper(),
        "HOST_PLATFORM": os_name.upper(),
        "CANONIZED_TARGET_PLATFORM": os_name if arch == "x86_64" else os_name + "-" + arch,
        "HARDWARE_ARCH": "64",
        "HARDWARE_TYPE": arch,
        "COMPILER_ID": "CLANG",
        "COMPILER_VERSION": "20",
        "_DEFAULT_LINKER_ID": "lld",
    }
    v[os_name.upper()] = "yes"
    v["OS_" + os_name.upper()] = "yes"
    if arch == "x86_64":
        v["ARCH_X86_64"] = "yes"
        v["HOST_ARCH_X86_64"] = "yes"
    else:
        v["ARCH_ARM64"] = "yes"
        v["ARCH_AARCH64"] = "yes"
        v["HOST_ARCH_ARM64"] = "yes"
        v["HOST_ARCH_AARCH64"] = "yes"
    if os_name == "darwin":
        v["OS_MACOS"] = "yes"
    return v


PLATFORMS = {
    "linux-x86_64": _platform("linux", "x86_64"),
    "linux-aarch64": _platform("linux", "arm64"),
    "darwin-x86_64": _platform("darwin", "x86_64"),
    "darwin-arm64": _platform("darwin", "arm64"),
}

# the -D flags of the GN build: tools are built from source (the open source
# tree has no build/prebuilt)
OVERRIDES = {
    "USE_PREBUILT_TOOLS": "no",
}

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


@dataclass
class Evaluated:
    path: str                       # the ya.make, relative to the root
    platform: str
    calls: list = field(default_factory=list)
    vars: dict = field(default_factory=dict)
    unknown: set = field(default_factory=set)   # variables read but never set


_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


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

    def base(self, name):
        """A variable of the configuration or the platform, or None."""
        if self.conf is not None:
            return self.conf.value(name) if self.conf.is_set(name) else None
        return self.platform.get(name)

    # -- files ----------------------------------------------------------

    def parsed(self, rel):
        f = self.cache.get(rel)
        if f is None:
            f = yamake.parse_file(os.path.join(self.root, rel), rel)
            self.cache[rel] = f
        return f

    # -- variables ------------------------------------------------------

    def expand(self, text, scope):
        def sub(m):
            name = m.group(1) or m.group(2)
            if name in scope.vars:
                return scope.vars[name]
            got = self.base(name)
            if got is not None:
                return got
            if name in scope.builtin:
                return scope.builtin[name]
            scope.unknown.add(name)
            return m.group(0)
        return _VAR_RE.sub(sub, text)

    def lookup(self, name, scope):
        if name in scope.vars:
            return scope.vars[name]
        return self.base(name)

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

    def run(self, rel):
        """Evaluates the ya.make `rel` (relative to the root)."""
        scope = _Scope(rel, self)
        self.block(self.parsed(rel).body, rel, scope)
        ev = Evaluated(rel, self.platform_name, scope.calls, scope.vars, scope.unknown)
        ev.cond_unset = scope.cond_unset
        return ev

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
        args = [self.expand(a.text, scope) for a in st.args]
        self.invoke(st.name, args, path, st.line, scope, ())

    def invoke(self, name, args, path, line, scope, via):
        if name == "INCLUDE":
            for a in args:
                self.include(a, path, scope)
            return
        if name == "SET":
            if args:
                scope.vars[args[0]] = " ".join(args[1:])
        elif name == "SET_APPEND":
            if args:
                old = self.lookup(args[0], scope) or ""
                scope.vars[args[0]] = (old + " " + " ".join(args[1:])).strip()
        elif name == "DEFAULT":
            if args and self.lookup(args[0], scope) is None:
                scope.vars[args[0]] = " ".join(args[1:])
        elif name == "ENABLE":
            for a in args:
                scope.vars[a] = "yes"
        elif name == "DISABLE":
            for a in args:
                scope.vars[a] = "no"
        ec = ECall(name, args, path, line, via)
        scope.calls.append(ec)
        if self.conf is not None and name not in LEAVES and name in self.conf.macros:
            m = self.pick(name, args)
            if m is not None and m.body:
                if len(via) >= 40 or name in via:
                    raise EvalError("%s:%d: macro recursion %s" % (path, line, " > ".join(via + (name,))))
                ec.expanded = True
                frame = macros.bind(macros.parse_params(m.params), args)
                self.macro_body(m.body, frame, path, line, scope, via + (name,))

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

    def frame_lookup(self, frame, scope, record=True):
        def lookup(name):
            if name in frame:
                return frame[name]
            if name in scope.vars:
                return scope.vars[name].split()
            got = self.base(name)
            if got is not None:
                return got.split()
            if name in scope.builtin:
                return [scope.builtin[name]]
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
                                 self.inline_call(scope, depth + 1))
        return call

    def frame_args(self, values, frame, scope):
        """Call arguments in a macro body: expanded, unquoted ones split at
        whitespace (a list parameter becomes several arguments)."""
        lookup = self.frame_lookup(frame, scope)
        out = []
        for v in values:
            text = macros.expand(v.text, lookup, scope.unknown, self.inline_call(scope))
            if v.quoted:
                out.append(text)
            else:
                out.extend(text.split())
        return out

    def macro_body(self, items, frame, path, line, scope, via):
        lookup = self.frame_lookup(frame, scope)
        for it in items:
            if isinstance(it, yaconf.ConfCall):
                self.invoke(it.name, self.frame_args(it.args, frame, scope), path, line, scope, via)
            elif isinstance(it, yaconf.Assign):
                if it.name.startswith("."):
                    # a property (.CMD, .SEM, .PEERDIR...): only the parameters
                    # are substituted
                    text = macros.expand(it.value, lambda n: frame.get(n))
                    scope.calls.append(ECall(it.name, [text], path, line, via, it.op))
                    continue
                text = macros.expand(it.value, lookup, scope.unknown, self.inline_call(scope))
                if it.op == "+=":
                    old = self.lookup(it.name, scope) or ""
                    scope.vars[it.name] = (old + " " + text).strip()
                else:
                    scope.vars[it.name] = text
                scope.calls.append(ECall(it.name, text.split(), path, line, via, it.op))
            elif isinstance(it, yaconf.When):
                def ex(v):
                    return " ".join(lookup(v[1]) or []) if v[0] == "var"                         else macros.expand(v[1], lookup)
                for cond, body in it.branches:
                    if confeval.eval_cond(confeval.parse_cond(cond), ex):
                        self.macro_body(body, frame, path, line, scope, via)
                        break
                else:
                    self.macro_body(it.otherwise, frame, path, line, scope, via)
            elif isinstance(it, yaconf.Select):
                got = macros.expand(it.expr, lookup)
                chosen = []
                for labels, body in it.cases:
                    if got in labels:
                        chosen = body
                        break
                    if "default" in labels:
                        chosen = body
                self.macro_body(chosen, frame, path, line, scope, via)
            elif isinstance(it, yaconf.Foreach):
                for word in macros.expand(it.items, lookup).split():
                    sub = dict(frame)
                    sub[it.var] = [word]
                    self.macro_body(it.body, sub, path, line, scope, via)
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


class _Scope:
    def __init__(self, rel, ev):
        self.vars = {}
        self.calls = []
        self.unknown = set()
        self.cond_unset = set()
        self.including = [rel]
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
