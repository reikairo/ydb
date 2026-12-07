"""The command language of .CMD properties: expands a command into words
with the roles its modifiers give them.

    ${mods:NAME}    the words of NAME (a macro parameter, else a variable,
                    expanded in turn in the same frame: ymake resolves the
                    references of a variable where the command is used)
    ${mods:"text"}  a literal
    $NAME, ${NAME}  the same without modifiers
    $MACRO(args)    the .CMD of the conf macro with its parameters bound; its
                    .PEERDIR and .ADDINCL are collected
    $IF(cond THEN a ELSE b)
    backslash-$     an escaped reference, expanded here
    "text"          a quoted word (the quotes are dropped)

Modifiers that change the words: nopath, noext, lastext, tolower, ext=
first, then defext=, then pre= and suf=, then join=, empty, not,
parse_bool, quo. The others are roles of
the words (input, output, tool, hide, noauto, addincl, main, global, tmp,
cwd, env, kv, stdout, output_include, from_input, late_out, rootrel, norel,
tobindir, context=...): kept on each word, with their argument if any.
"""

import os
import re
from dataclasses import dataclass, field

import macros
import yaconf

_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TRUE = ("true", "yes", "1", "on")


class _Arg(str):
    """An argument of a macro call with the roles of its word (input, tmp)."""

    def __new__(cls, text, roles, ref):
        s = super().__new__(cls, text)
        s.roles = roles
        s.ref = ref
        return s


@dataclass
class Word:
    text: str
    roles: dict = field(default_factory=dict)   # role -> argument ('' if none)
    ref: str = None     # the text of the reference with the roles, without
                        # the literal text glued to it (--defines=${output:X})

    def has(self, role):
        return role in self.roles


@dataclass
class Command:
    words: list
    peerdirs: list = field(default_factory=list)    # from .PEERDIR of the macros called
    addincl: list = field(default_factory=list)     # from .ADDINCL of the macros called
    macros: list = field(default_factory=list)      # the macros called, in order

    def with_role(self, role, without=()):
        return [w for w in self.words if w.has(role) and not any(w.has(x) for x in without)]


_TRANSFORMS = {"pre", "suf", "nopath", "noext", "lastext", "tolower", "join", "empty",
               "not", "parse_bool", "ext", "quo", "defext", "clear"}


class CmdEval:
    def __init__(self, evaluator, scope):
        self.ev = evaluator
        self.scope = scope
        self.conf = evaluator.conf

    # -- variables ------------------------------------------------------

    def raw(self, name, frame):
        """The words or the raw text of NAME: ([str], None) for a macro
        parameter, (None, text) for a variable, (None, None) if unknown."""
        if name in frame:
            return frame[name], None
        sc = self.scope
        if name in sc.vars:
            return None, self.ev.var_raw(name, sc)
        if name in sc.builtin:
            return [sc.builtin[name]], None
        if name == "B":
            return ["$(BUILD_ROOT)"], None
        if name == "S":
            return ["$(SOURCE_ROOT)"], None
        if self.conf is not None and (name in self.conf.raw or name in self.conf.ops):
            return None, self.ev.conf_raw(name, sc)
        return None, None

    # -- expansion ------------------------------------------------------

    def run(self, cmd, frame):
        out = Command([])
        out.words = self.expand(cmd, frame, out, ())
        return out

    def expand(self, text, frame, out, stack):
        """[Word] of `text`."""
        if len(stack) > 60:
            return []
        words = []
        i = 0
        n = len(text)
        cur = None          # the word being built: [Word] (a piece can give several)

        def flush():
            nonlocal cur
            if cur:
                words.extend(w for w in cur if w.text != "" or w.roles)
            cur = None

        def add(pieces):
            nonlocal cur
            if cur is None:
                cur = list(pieces)
                return
            if not pieces:
                return
            if cur:
                last = cur[-1]
                first = pieces[0]
                merged = Word(last.text + first.text, dict(last.roles), first.ref or last.ref)
                merged.roles.update(first.roles)
                cur[-1] = merged
                cur.extend(pieces[1:])
            else:
                cur = list(pieces)

        while i < n:
            c = text[i]
            if c.isspace():
                flush()
                i += 1
                continue
            if c == "\\" and i + 1 < n:
                if text[i + 1] == "$":
                    i += 1
                    continue
                if text[i + 1] == "\n":
                    i += 2
                    continue
                add([Word(text[i + 1])])
                i += 2
                continue
            if c == '"':
                j = i + 1
                while j < n and text[j] != '"':
                    j += 2 if text[j] == "\\" else 1
                inner = text[i + 1:j]
                got = self.expand(inner, frame, out, stack)
                add([Word(" ".join(w.text for w in got), _merge_roles(got))] if got else [Word("")])
                i = j + 1
                continue
            if c != "$" or i + 1 >= n:
                add([Word(c)])
                i += 1
                continue
            nxt = text[i + 1]
            if nxt == "{":
                end = macros._scan_brace(text, i)
                add(self.reference(text[i + 2:end - 1], frame, out, stack))
                i = end
                continue
            if nxt == "(":
                # $(BUILD_ROOT) and the like: kept
                end = text.find(")", i)
                end = n if end < 0 else end + 1
                add([Word(text[i:end])])
                i = end
                continue
            m = _NAME_RE.match(text, i + 1)
            if not m:
                add([Word(c)])
                i += 1
                continue
            name = m.group(0)
            if m.end() < n and text[m.end()] == "(":
                end = macros._scan_paren(text, m.end())
                got = self.call(name, text[m.end() + 1:end - 1], frame, out, stack)
                if got is not None:
                    add(got)
                    i = end
                    continue
            add(self.value(name, frame, out, stack))
            i = m.end()
        flush()
        return words

    def value(self, name, frame, out, stack):
        if name in stack:
            return []
        words, text = self.raw(name, frame)
        if words is not None:
            return [Word(str(w), dict(w.roles), w.ref) if isinstance(w, _Arg) else Word(w)
                    for w in words]
        if text is not None:
            return self.expand(text, frame, out, stack + (name,))
        return [Word("$" + name)]

    def reference(self, inner, frame, out, stack):
        mods_text, colon, name = inner.rpartition(":")
        if not colon:
            name, mods_text = inner, ""
        name = name.strip()
        if name.startswith('"'):
            got = self.expand(name[1:-1] if name.endswith('"') else name[1:], frame, out, stack)
            got = [Word(" ".join(w.text for w in got))] if got else [Word("")]
        elif _NAME_RE.fullmatch(name):
            got = self.value(name, frame, out, stack)
        else:
            return [Word("${" + inner + "}")]
        mods = _split_mods(mods_text)
        # path changes first, then prefixes and suffixes, then the rest
        order = {"nopath": 0, "noext": 0, "lastext": 0, "tolower": 0, "ext": 0, "defext": 1,
                 "clear": 1, "pre": 2, "suf": 2}
        # ext= with noext also takes a word whose name without its last
        # extension ends so: ${pre=$_LANG_CFLAGS_BISON;clear;ext=.y;noext;
        # input:SRC} gives the flags to re_parser.y.cpp in the ya graph (and
        # ${suf=-sources.jar;noext;ext=.jar:...} keeps foo.jar)
        if any(mname == "noext" for mname, _ in mods):
            mods = [("ext_stem", arg) if mname == "ext" else (mname, arg) for mname, arg in mods]
            order["ext_stem"] = 0
        # `path`: the same words without the decorations of the command line:
        # a prefix ending in a space, a suffix starting with a space or ':'
        # (${pre=--config ;input:CONFIG}, ${suf=\:;input:Files} of ARCHIVE:
        # the input is the file)
        path = list(got)
        for mname, arg in sorted(mods, key=lambda m: order.get(m[0], 3)):
            if mname in _TRANSFORMS or mname == "ext_stem":
                # a variable whose value refers to others (pre=$_LANG_CFLAGS_BISON:
                # "-Wno-... $_DISABLE_CLANG_COVERAGE_CFLAGS") is expanded again
                for _ in range(8):
                    if not arg or "$" not in arg:
                        break
                    got_arg = " ".join(w.text for w in self.expand(arg, frame, out, stack) if w.text)
                    if got_arg == arg:
                        break
                    arg = got_arg
                arg = arg.replace("\\:", ":") if arg else arg
                got = _transform(mname, arg, got)
                decoration = ((mname == "pre" and arg[-1:].isspace())
                              or (mname == "suf" and (arg[:1].isspace() or arg[:1] == ":")))
                if not decoration:
                    path = _transform(mname, arg, path)
        roles = {mname: arg for mname, arg in mods if mname not in _TRANSFORMS}
        if any(mname == "nopath" for mname, _ in mods):
            roles["_nopath"] = ""   # the directories were dropped (see model._output_path)
        if roles:
            same = len(path) == len(got)
            got = [Word(w.text, dict(w.roles, **roles), path[k].text if same else w.text)
                   for k, w in enumerate(got)]
        return got

    def call(self, name, argtext, frame, out, stack):
        if name == "IF":
            return self.if_(argtext, frame, out, stack)
        if self.conf is None or name not in self.conf.macros:
            return None
        # an input or a temporary file passed as an argument stays one where
        # the macro names its parameter: $_SRC_yasm_helper($SRC ${input:SRC})
        # gives ${SRCIN} the input (yasm reads it from the source root), $SRC
        # stays a name
        args = [_Arg(w.text, w.roles, w.ref) if "input" in w.roles or "tmp" in w.roles else w.text
                for w in self.expand(argtext, frame, out, stack)]
        m = self.ev.pick(name, args)
        if m is None:
            return None
        sub = macros.bind(macros.parse_params(m.params), args)
        out.macros.append(name)
        cmd = None
        for it in m.body:
            if isinstance(it, yaconf.Assign):
                if it.name == ".CMD" and cmd is None:
                    cmd = it.value
                elif it.name == ".PEERDIR":
                    out.peerdirs.extend(w.text for w in self.expand(it.value, sub, out, stack))
                elif it.name == ".ADDINCL":
                    out.addincl.extend(w.text for w in self.expand(it.value, sub, out, stack))
        if cmd is None:
            return []
        return self.expand(cmd, sub, out, stack + ("()" + name,))

    def if_(self, argtext, frame, out, stack):
        parts = {"": [], "THEN": [], "ELSE": []}
        key = ""
        for tok in _split_top(argtext):
            if tok in ("THEN", "ELSE"):
                key = tok
                continue
            parts[key].append(tok)
        cond = self.expand(" ".join(parts[""]), frame, out, stack)
        truth = any(w.text.lower() in _TRUE for w in cond)
        return self.expand(" ".join(parts["THEN" if truth else "ELSE"]), frame, out, stack)


def _merge_roles(words):
    roles = {}
    for w in words:
        roles.update(w.roles)
    return roles


def _split_mods(text):
    out = []
    if not text:
        return out
    depth = 0
    cur = []
    for c in text:
        if c in "{(":
            depth += 1
        elif c in "})":
            depth -= 1
        if c == ";" and depth == 0:
            out.append("".join(cur))
            cur = []
            continue
        cur.append(c)
    out.append("".join(cur))
    res = []
    for m in out:
        name, eq, arg = m.partition("=")
        res.append((name.strip(), arg))
    return res


def _split_top(text):
    """Words at depth 0 (parentheses, braces and quotes kept together)."""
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
        if c in "({":
            depth += 1
        elif c in ")}":
            depth -= 1
        if c.isspace() and depth == 0:
            if cur:
                out.append("".join(cur))
                cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    if cur:
        out.append("".join(cur))
    return out


def _transform(name, arg, words):
    if name == "pre":
        return [Word(arg + w.text, w.roles) for w in words]
    if name == "suf":
        return [Word(w.text + arg, w.roles) for w in words]
    if name == "nopath":
        return [Word(os.path.basename(w.text), w.roles) for w in words]
    if name == "noext":
        return [Word(os.path.splitext(w.text)[0], w.roles) for w in words]
    if name == "lastext":
        return [Word(w.text.rsplit(".", 1)[1] if "." in os.path.basename(w.text) else "", w.roles)
                for w in words]
    if name == "defext":
        return [Word(w.text if "." in os.path.basename(w.text) else w.text + arg, w.roles)
                for w in words]
    if name == "tolower":
        return [Word(w.text.lower(), w.roles) for w in words]
    if name == "quo":
        return [Word('"%s"' % w.text, w.roles) for w in words]
    if name == "join":
        return [Word(arg.join(w.text for w in words), _merge_roles(words))] if words else []
    if name == "ext":
        exts = [e for e in arg.split(":") if e]
        return [w for w in words if any(w.text.endswith(e) for e in exts)]
    if name == "ext_stem":
        exts = [e for e in arg.split(":") if e]
        return [w for w in words
                if any(w.text.endswith(e) or os.path.splitext(w.text)[0].endswith(e) for e in exts)]
    if name == "clear":
        return [Word("", w.roles) for w in words]
    if name == "empty":
        return [Word("true" if not any(w.text for w in words) else "false")]
    if name == "not":
        return [Word("false" if any(w.text.lower() in _TRUE for w in words) else "true")]
    if name == "parse_bool":
        return [Word("true" if any(w.text.lower() in _TRUE for w in words) else "false")]
    return words
