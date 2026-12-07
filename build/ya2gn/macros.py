"""Macros of the ymake configuration: parameters, binding of call
arguments, and expansion of references with modifiers.

Parameters (`macro NAME(params) { ... }`), separated by commas:

    "lit"           the macro is a specialization for this first argument
                    (_SRC("cpp", SRC, SRCFLAGS...))
    NAME            positional
    NAME...         the rest of the positional arguments
    NAME[]          keyword with values: from the word NAME to the next keyword
    NAME{mod}[]     the same; the modifier (input, output, tool) is kept
    NAME=default    keyword with one value
    NAME?"a":"b"    flag keyword: "a" if the word NAME is present, else "b"
    NAME?           flag keyword: "yes" or "" (an assumption: the one use,
                    LARGE_FILES(AUTOUPDATED?), never reads the value)

A bound value is a list of words. References in macro bodies:

    $NAME  ${NAME}  ${mod;mod=arg;...:NAME}
    $MACRO(args)      a macro used as a function: the text of its .CMD with the
                      parameters bound (given by the `call` callback)
    backslash-$...    escaped: kept as written for a later expansion

Modifiers applied here: pre=, suf=, lastext, ext= (filter), noext, nopath,
hide (drops the value). The others (input, output, tool, noauto, rootrel,
context=, kv, ...) only mark how a command uses the value and are kept as
no-ops: they matter for .CMD, which is not evaluated here.
"""

import os
import re
from dataclasses import dataclass


@dataclass
class Param:
    name: str
    kind: str        # literal, pos, rest, array, single, flag
    default: str = ""    # single: the default; flag: the value when absent
    present: str = ""    # flag: the value when present
    mod: str = ""        # array: {mod}


def _split_commas(text):
    out = []
    cur = []
    depth = 0
    i = 0
    while i < len(text):
        c = text[i]
        if c == '"':
            j = i + 1
            while j < len(text) and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            cur.append(text[i:j + 1])
            i = j + 1
            continue
        if c in "({[":
            depth += 1
        elif c in ")}]":
            depth -= 1
        elif c == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def _unquote(s):
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


_cache = {}


def parse_params(text):
    got = _cache.get(text)
    if got is not None:
        return got
    params = []
    for p in _split_commas(text):
        if p.startswith('"'):
            params.append(Param(_unquote(p), "literal"))
            continue
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*\.\.\.", p)
        if m:
            params.append(Param(m.group(1), "rest"))
            continue
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:\{([^}]*)\})?\s*\[\]", p)
        if m:
            params.append(Param(m.group(1), "array", mod=m.group(2) or ""))
            continue
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*\?\s*(\"[^\"]*\"|[^:]*)\s*:\s*(\"[^\"]*\"|.*)", p)
        if m:
            params.append(Param(m.group(1), "flag", default=_unquote(m.group(3)),
                                present=_unquote(m.group(2))))
            continue
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*\?", p)
        if m:
            params.append(Param(m.group(1), "flag", default="", present="yes"))
            continue
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)", p, re.S)
        if m:
            params.append(Param(m.group(1), "single", default=_unquote(m.group(2))))
            continue
        m = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", p)
        if m:
            params.append(Param(p, "pos"))
            continue
        raise ValueError("bad macro parameter %r in (%s)" % (p, text))
    _cache[text] = params
    return params


def literal(params):
    """The first-argument literal of a specialization, or None."""
    return params[0].name if params and params[0].kind == "literal" else None


def bind(params, args):
    """{name: [word]} for the call arguments `args` ([str])."""
    keywords = {p.name: p for p in params if p.kind in ("array", "single", "flag")}
    out = {}
    for p in params:
        if p.kind == "flag":
            out[p.name] = [p.default] if p.default else []
        elif p.kind == "single":
            out[p.name] = [p.default] if p.default else []
        elif p.kind in ("array", "rest", "pos"):
            out[p.name] = []
    positional = []
    current = None
    seen_single = set()
    i = 0
    while i < len(args):
        a = args[i]
        kw = keywords.get(a)
        if kw is not None:
            if kw.kind == "flag":
                out[kw.name] = [kw.present] if kw.present else []
                current = None
            elif kw.kind == "single":
                # an empty value leaves the next keyword next ($RUN_PROGRAM(...
                # STDOUT $STDOUT STDOUT_NOAUTO $STDOUT_NOAUTO) of RUN_PY3_PROGRAM)
                if i + 1 < len(args) and args[i + 1] not in keywords:
                    out[kw.name] = [args[i + 1]]
                    i += 1
                seen_single.add(kw.name)
                current = None
            else:
                current = kw.name
            i += 1
            continue
        if current is not None:
            out[current].append(a)
        else:
            positional.append(a)
        i += 1
    rest = None
    for p in params:
        if p.kind == "literal":
            if positional and positional[0] == p.name:
                positional.pop(0)
        elif p.kind == "pos":
            out[p.name] = [positional.pop(0)] if positional else []
        elif p.kind == "rest":
            rest = p.name
    if rest is not None:
        out[rest] = positional
    return out


# -- references with modifiers -------------------------------------------

_ORDER = {"nopath": 0, "noext": 0, "lastext": 0, "tolower": 0, "ext": 0, "defext": 1,
          "pre": 2, "suf": 2}


def _apply(mods, words):
    """The modifiers in ymake's order, whatever the order written: the path
    first, then defext, then pre/suf (${suf=Lexer.cpp;noext:GRAMMAR})."""
    parts = [(m.partition("=")[0].strip(), m.partition("=")[2]) for m in mods]
    for name, arg in sorted(parts, key=lambda p: _ORDER.get(p[0], 3)):
        if name == "pre":
            words = [arg + w for w in words]
        elif name == "suf":
            words = [w + arg for w in words]
        elif name == "lastext":
            words = [w.rsplit(".", 1)[1] if "." in os.path.basename(w) else "" for w in words]
        elif name == "ext":
            exts = arg.split(":") if arg else []
            words = [w for w in words if any(w.endswith("." + e) or w.endswith(e) for e in exts)]
        elif name == "noext":
            words = [os.path.splitext(w)[0] for w in words]
        elif name == "nopath":
            words = [os.path.basename(w) for w in words]
        elif name == "tolower":
            words = [w.lower() for w in words]
        elif name == "defext":
            words = [w if "." in os.path.basename(w) else w + arg for w in words]
        elif name == "hide":
            words = []
    return words


def _scan_brace(text, i):
    """The index after the '}' closing the '${' at text[i]."""
    depth = 0
    j = i + 1
    while j < len(text):
        c = text[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return j + 1
        elif c == '"':
            j += 1
            while j < len(text) and text[j] != '"':
                j += 1
        j += 1
    return len(text)


def _scan_paren(text, i):
    """The index after the ')' closing the '(' at text[i]."""
    depth = 0
    j = i
    while j < len(text):
        c = text[j]
        if c == "\\":
            j += 2
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        elif c == '"':
            j += 1
            while j < len(text) and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
        j += 1
    return len(text)


_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _reference_end(text, i):
    """The index after the reference starting with the '$' at text[i]."""
    if i + 1 < len(text) and text[i + 1] == "{":
        return _scan_brace(text, i)
    m = _NAME_RE.match(text, i + 1)
    return m.end() if m else i + 1


def expand(text, lookup, unknown=None, call=None, params=None, literals=True):
    """Expands $NAME, ${NAME} and ${mods:NAME}; `lookup(name)` gives a list of
    words or None (unknown: the reference stays as written and its name goes
    to `unknown`). `call(name, argtext)` gives the text of $NAME(args) or
    None if NAME is not a macro."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n and text[i + 1] == "$":
            end = _reference_end(text, i + 1)
            ref = text[i + 1:end]
            if params:
                # the reference waits, the macro parameters inside it do not
                # (\${tool:"$Tool"})
                ref = ref[0] + re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
                                     lambda m: " ".join(params[m.group(1) or m.group(2)])
                                     if (m.group(1) or m.group(2)) in params else m.group(0), ref[1:])
            out.append(ref)
            i = end
            continue
        if c != "$" or i + 1 >= n:
            out.append(c)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt == "{":
            end = _scan_brace(text, i)
            inner = text[i + 2:end - 1]
            mods_text, colon, name = inner.rpartition(":")
            if not colon:
                name, mods_text = inner, ""
            name = name.strip()
            if re.fullmatch(r"[A-Za-z0-9_]*(?:\$[A-Za-z_][A-Za-z0-9_]*[A-Za-z0-9_]*)+", name):
                # the name of the variable is made of the values of others
                # (${suf=Visitor.h;noext:$VISITOR} and ${_ANTLR4_VISITOR_$VISITOR},
                # VISITOR?"GRAMMAR":"_ANTLR4_EMPTY": -visitor or -no-visitor)
                def part(m):
                    got = lookup(m.group(1))
                    return got[0] if got else m.group(0)
                name = re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*)", part, name)
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                # a quoted literal (${input:"x"}) or something unparsed
                lit = _unquote(name)
                if name.startswith('"') and not literals:
                    # kept for the command (${input:"build/scripts/x.py"} in a
                    # variable: the roles count where the command is made)
                    out.append(text[i:end])
                elif name.startswith('"'):
                    mods = [expand(m, lookup, unknown) for m in mods_text.split(";")] if mods_text else []
                    out.append(" ".join(_apply(mods, [lit])))
                else:
                    out.append(text[i:end])
                i = end
                continue
            words = lookup(name)
            if words is None:
                if unknown is not None:
                    unknown.add(name)
                out.append(text[i:end])
            else:
                mods = [expand(m, lookup, unknown) for m in mods_text.split(";")] if mods_text else []
                out.append(" ".join(_apply(mods, words)))
            i = end
            continue
        m = _NAME_RE.match(text, i + 1)
        if not m:
            out.append(c)
            i += 1
            continue
        name = m.group(0)
        if call is not None and m.end() < n and text[m.end()] == "(":
            end = _scan_paren(text, m.end())
            got = call(name, expand(text[m.end() + 1:end - 1], lookup, unknown, call, params))
            if got is not None:
                out.append(got)
                i = end
                continue
        words = lookup(name)
        if words is None:
            if unknown is not None:
                unknown.add(name)
            out.append(text[i:m.end()])
        else:
            out.append(" ".join(words))
        i = m.end()
    return "".join(out)
