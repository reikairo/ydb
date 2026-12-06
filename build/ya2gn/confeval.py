"""Evaluates the ymake configuration (build/ymake.core.conf and its imports)
for one platform: the global variables after the top-level assignments,
`when` chains and `select`s, and the tables of macros (by name: a list,
specializations included), modules and multimodules by name.

Conditions of `when`:

    cond    := or
    or      := and ( '||' and )*
    and     := not ( '&&' not )*
    not     := '!' not | primary
    primary := '(' cond ')' ( ('==' | '!=') value )? | value ( ('==' | '!=') value | 'in' '[' value (',' value)* ']' )?
    value   := '$' NAME | '${' NAME '}' | '"' text '"'

A bare value is true unless it expands to '', 'no', 'false', '0' or 'off'.

Variables are kept as written (ymake expands them where they are used) and
expanded on lookup; `X = $X more` refers to the previous value of X.
"""

import os
import re
from dataclasses import dataclass

import yaconf

_FALSY = ("", "no", "false", "0", "off")
_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


class CondError(Exception):
    pass


# -- conditions ----------------------------------------------------------

_TOKEN_RE = re.compile(r"""
    \s+
  | (?P<op>==|!=|&&|\|\||!|\(|\)|\[|\]|,)
  | (?P<str>"(?:\\.|[^"\\])*")
  | (?P<var>\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*)
  | (?P<word>[A-Za-z_][A-Za-z0-9_]*)
""", re.X)


def _tokens(text):
    out = []
    pos = 0
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:
            raise CondError("bad condition at %r: %s" % (text[pos:pos + 20], text))
        pos = m.end()
        if m.group("op"):
            out.append(("op", m.group("op")))
        elif m.group("str"):
            out.append(("str", m.group("str")[1:-1]))
        elif m.group("var"):
            out.append(("var", m.group("var").strip("${}")))
        elif m.group("word"):
            out.append(("word", m.group("word")))
    return out


class _CondParser:
    def __init__(self, text):
        self.text = text
        self.toks = _tokens(text)
        self.i = 0

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def take(self, kind=None, value=None):
        tok = self.peek()
        if (kind and tok[0] != kind) or (value and tok[1] != value):
            raise CondError("expected %s in condition: %s" % (value or kind, self.text))
        self.i += 1
        return tok

    def parse(self):
        node = self.or_()
        if self.i != len(self.toks):
            raise CondError("trailing %r in condition: %s" % (self.peek()[1], self.text))
        return node

    def or_(self):
        items = [self.and_()]
        while self.peek() == ("op", "||"):
            self.i += 1
            items.append(self.and_())
        return items[0] if len(items) == 1 else ("or", items)

    def and_(self):
        items = [self.not_()]
        while self.peek() == ("op", "&&"):
            self.i += 1
            items.append(self.not_())
        return items[0] if len(items) == 1 else ("and", items)

    def not_(self):
        if self.peek() == ("op", "!"):
            self.i += 1
            return ("not", self.not_())
        return self.primary()

    def value(self):
        kind, v = self.peek()
        if kind not in ("var", "str"):
            raise CondError("expected a value in condition: %s" % self.text)
        self.i += 1
        return (kind, v)

    def primary(self):
        if self.peek() == ("op", "("):
            self.i += 1
            node = self.or_()
            self.take("op", ")")
            if self.peek() not in (("op", "=="), ("op", "!=")):
                return node
            lhs = ("cond", node)
        else:
            lhs = self.value()
        tok = self.peek()
        if tok in (("op", "=="), ("op", "!=")):
            self.i += 1
            return ("eq" if tok[1] == "==" else "ne", lhs, self.value())
        if tok == ("word", "in"):
            self.i += 1
            self.take("op", "[")
            items = [self.value()]
            while self.peek() == ("op", ","):
                self.i += 1
                items.append(self.value())
            self.take("op", "]")
            return ("in", lhs, items)
        return ("val", lhs)


_cond_cache = {}


def parse_cond(text):
    node = _cond_cache.get(text)
    if node is None:
        node = _CondParser(text).parse()
        _cond_cache[text] = node
    return node


def eval_cond(node, expand_value):
    """`expand_value(value)` gives the text of a ('var', NAME) or ('str', TEXT);
    a parenthesized condition compared with a value is 'yes' or 'no'."""
    def expand(v):
        if v[0] == "cond":
            return "yes" if eval_cond(v[1], expand_value) else "no"
        return expand_value(v)
    kind = node[0]
    if kind == "or":
        return any(eval_cond(n, expand_value) for n in node[1])
    if kind == "and":
        return all(eval_cond(n, expand_value) for n in node[1])
    if kind == "not":
        return not eval_cond(node[1], expand_value)
    if kind == "eq":
        return expand(node[1]) == expand(node[2])
    if kind == "ne":
        return expand(node[1]) != expand(node[2])
    if kind == "in":
        lhs = expand(node[1])
        return any(lhs == expand(v) for v in node[2])
    if kind == "val":
        return expand(node[1]).lower() not in _FALSY
    raise CondError("unknown node %r" % (node,))


# -- the configuration ---------------------------------------------------

@dataclass
class Op:
    """An assignment to a variable."""
    op: str             # '=' or '+='
    raw: str            # as written (in a macro body: the parameters substituted)
    conds: tuple = ()   # (Cond...) all of which must hold


@dataclass
class Cond:
    kind: str           # 'when' or 'select'
    text: str           # the condition, or the select expression
    frame: dict         # the macro parameters it sees
    expect: bool = True     # when: the value the condition must have
    labels: tuple = None    # select: the labels of the case, None for default
    all_labels: tuple = ()  # select: the labels of all cases


class Conf:
    """The configuration for one platform. `platform` is the dict of the
    variables ymake_conf.py emits (evaluate.PLATFORMS); `overrides` are
    fixed like `ya make -DNAME=VALUE`: `=` in the conf does not change
    them, `+=` appends (as ya's -DCFLAGS=... gets the conf CFLAGS+=)."""

    def __init__(self, root, platform, parse_cache=None, overrides=None, toolchain=()):
        self.root = root
        self.conf_root = os.path.join(root, "build")
        self.overrides = dict(overrides or {})
        self.raw = dict(platform)
        self.raw.update(self.overrides)
        self.platform = dict(platform)
        self.ops = {}               # name -> [Op]: every assignment, with its conditions
        self.conditional = set()    # names with an assignment under when/select
        self.macros = {}
        self.modules = {}
        self.multimodules = {}
        self.submodules = {}        # name -> the multimodule it is a variant of
        self.files = []
        self.skipped = {}           # kind of top-level item -> count
        self.cache = parse_cache if parse_cache is not None else {}
        self._expanded = {}
        self._import("${CONF_ROOT}/ymake.core.conf")
        # what ymake_conf.py prints after the core: the compiler and linker
        # variables and their conf files (toolchain.items)
        late = []
        for name, op, value in toolchain:
            if name == "@import":
                late.append(yaconf.Import(op, 0))
            else:
                late.append(yaconf.Assign(name, op, value, 0))
        self._items(late)

    # -- loading --------------------------------------------------------

    def _import(self, path):
        real = path.replace("${CONF_ROOT}", self.conf_root)
        rel = os.path.relpath(real, self.root)
        if rel in self.files:
            return
        self.files.append(rel)
        parsed = self.cache.get(rel)
        if parsed is None:
            parsed = yaconf.parse_file(real, rel)
            self.cache[rel] = parsed
        self._items(parsed.body)

    def _items(self, items, conds=(), eager=True):
        """Top-level items. `eager`: on the branch the conf itself takes (raw,
        value()); every assignment is also recorded in ops with the
        conditions of its when/select branches, which hold or not in each
        module: ymake reads them there (_BISON_HEADER waits for
        ENABLE(_BISON_FLEX_SET_DEFAULTS) of a module)."""
        for it in items:
            if isinstance(it, yaconf.Import):
                if eager:
                    self._import(it.path)
            elif isinstance(it, yaconf.Assign):
                if it.name in self.overrides and it.op != "+=":
                    continue
                self.ops.setdefault(it.name, []).append(Op(it.op, it.value, conds))
                if conds:
                    self.conditional.add(it.name)
                if eager:
                    self.assign(it.name, it.op, it.value)
            elif isinstance(it, yaconf.When):
                chosen = None
                if eager:
                    for k, (cond, body) in enumerate(it.branches):
                        if self.truth(cond):
                            chosen = k
                            break
                    else:
                        chosen = len(it.branches)
                prior = ()
                for k, (cond, body) in enumerate(it.branches):
                    self._items(body, conds + prior + (Cond("when", cond, {}),), eager and chosen == k)
                    prior += (Cond("when", cond, {}, expect=False),)
                self._items(it.otherwise, conds + prior, eager and chosen == len(it.branches))
            elif isinstance(it, yaconf.Select):
                picked = self.select(it) if eager else None
                every = tuple(l for labels, _ in it.cases for l in labels if l != "default")
                for labels, body in it.cases:
                    own = None if "default" in labels else tuple(labels)
                    self._items(body, conds + (Cond("select", it.expr, {}, labels=own, all_labels=every),),
                                eager and picked is body)
            elif not eager:
                continue
            elif isinstance(it, yaconf.Macro):
                # a name may have specializations by the first argument
                self.macros.setdefault(it.name, []).append(it)
            elif isinstance(it, yaconf.Module):
                self.modules[it.name] = it
            elif isinstance(it, yaconf.MultiModule):
                self.multimodules[it.name] = it
                for sub in it.body:
                    if isinstance(sub, yaconf.Module):
                        self.submodules[sub.name] = it.name
                        self.modules.setdefault(sub.name, sub)
            else:
                kind = type(it).__name__
                self.skipped[kind] = self.skipped.get(kind, 0) + 1

    def assign(self, name, op, value):
        if name in self.overrides and op != "+=":
            return
        self._expanded.clear()
        old = self.raw.get(name, "")
        if op == "+=":
            self.raw[name] = (old + " " + value).strip() if old else value
            return
        if re.search(r"\$\{?%s\b\}?" % re.escape(name), value):
            value = re.sub(r"\$\{%s\}|\$%s\b" % (re.escape(name), re.escape(name)),
                           lambda m: old, value)
        self.raw[name] = value

    def select(self, sel):
        """The items of the matching case of a `select`."""
        got = self.expand(sel.expr)
        default = []
        for labels, body in sel.cases:
            if got in labels:
                return body
            if "default" in labels:
                default = body
        return default

    # -- values ---------------------------------------------------------

    def expand(self, text, stack=()):
        def sub(m):
            return self.value(m.group(1) or m.group(2), stack)
        return _VAR_RE.sub(sub, text)

    def value(self, name, stack=()):
        """The expanded value of a variable; '' if unset."""
        got = self._expanded.get(name)
        if got is not None:
            return got
        if name in stack:
            return ""
        raw = self.raw.get(name)
        if raw is None:
            return ""
        got = self.expand(raw, stack + (name,))
        self._expanded[name] = got
        return got

    def module_chain(self, name, multimodule=None):
        """The definitions of module `name` and its bases, the base first.
        A variant of a multimodule is looked up in it: variant names repeat
        (PY3 of PY23_LIBRARY and of PY23_NATIVE_LIBRARY differ)."""
        chain = []
        if multimodule in self.multimodules:
            for sub in self.multimodules[multimodule].body:
                if isinstance(sub, yaconf.Module) and sub.name == name:
                    chain.append(sub)
                    name = sub.base
                    break
        while name:
            m = self.modules.get(name)
            if m is None or m in chain:
                break
            chain.append(m)
            name = m.base
        return chain[::-1]

    def is_set(self, name):
        return name in self.raw

    def truth(self, cond):
        def ex(v):
            return self.value(v[1]) if v[0] == "var" else self.expand(v[1])
        return eval_cond(parse_cond(cond), ex)
