"""Recursive-descent parser of the ymake configuration language
(build/ymake.core.conf and the build/conf/*.conf it imports).

    file      := item*
    item      := import | macro | module | multimodule | when_chain
               | assign | call
    import    := '@import' STRING
    macro     := 'macro' NAME '(' params ')' '{' item* '}'
    module    := 'module' NAME ( ':' NAME )? '{' item* '}'
    multimodule := 'multimodule' NAME '{' item* '}'
    when_chain:= 'when' '(' cond ')' '{' item* '}'
                 ( 'elsewhen' '(' cond ')' '{' item* '}' )*
                 ( 'otherwise' '{' item* '}' )?
    assign    := ( NAME | '.' NAME ) ( '=' | '+=' ) VALUE   (to the end of the
                 line; a trailing '\\' continues it)
    call      := NAME '(' args ')'                         (args as in ya.make)

Conditions of `when`, parameters of macros and values are kept as text here:
their own small grammars are parsed where they are evaluated.
"""

from dataclasses import dataclass, field

from yamake import Lexer, ParseError, STRING, Value


@dataclass
class Import:
    path: str
    line: int


@dataclass
class Assign:
    name: str        # '.CMD' for a property
    op: str          # '=' or '+='
    value: str
    line: int


@dataclass
class ConfCall:
    name: str
    args: list       # [Value]
    line: int


@dataclass
class Macro:
    name: str
    params: str
    body: list
    line: int


@dataclass
class Module:
    name: str
    base: str        # '' if none
    body: list
    line: int


@dataclass
class MultiModule:
    name: str
    body: list
    line: int


@dataclass
class When:
    # [(cond_text, [item])]; the first is `when`, the rest `elsewhen`
    branches: list
    otherwise: list
    line: int


@dataclass
class Select:
    expr: str
    # [([labels], [item])]; a label is a string or 'default'
    cases: list
    line: int


@dataclass
class Foreach:
    var: str
    items: str       # the expression after ':'
    body: list
    line: int


@dataclass
class ConfFile:
    path: str
    body: list = field(default_factory=list)


class _Parser:
    def __init__(self, text, path):
        self.text = text
        self.path = path
        self.pos = 0
        self.line = 1

    def error(self, message):
        raise ParseError(self.path, self.line, message)

    # -- low level ------------------------------------------------------

    def peek(self, n=1):
        return self.text[self.pos:self.pos + n]

    def skip_ws(self):
        """Skips whitespace, newlines and comments (a '#' at the start of a
        token)."""
        text = self.text
        while self.pos < len(text):
            c = text[self.pos]
            if c == "\n":
                self.line += 1
                self.pos += 1
            elif c in " \t\r\f\v":
                self.pos += 1
            elif c == "\\" and self.peek(2) == "\\\n":
                self.line += 1
                self.pos += 2
            elif c == "#":
                while self.pos < len(text) and text[self.pos] != "\n":
                    self.pos += 1
            else:
                return

    def expect(self, s):
        self.skip_ws()
        if not self.text.startswith(s, self.pos):
            self.error("expected %r, got %r" % (s, self.text[self.pos:self.pos + 30]))
        self.pos += len(s)

    def name(self):
        self.skip_ws()
        start = self.pos
        text = self.text
        while self.pos < len(text) and (text[self.pos].isalnum() or text[self.pos] == "_"):
            self.pos += 1
        if start == self.pos:
            self.error("expected a name, got %r" % text[self.pos:self.pos + 30])
        return text[start:self.pos]

    def balanced(self):
        """The text inside '(' ... ')' (the '(' already consumed), with nested
        parentheses and strings; consumes the closing ')'."""
        text = self.text
        start = self.pos
        depth = 0
        while self.pos < len(text):
            c = text[self.pos]
            if c == "\\" and self.pos + 1 < len(text):
                if text[self.pos + 1] == "\n":
                    self.line += 1
                self.pos += 2
                continue
            if c == "\n":
                self.line += 1
            elif c == '"':
                self.pos += 1
                while self.pos < len(text) and text[self.pos] != '"':
                    if text[self.pos] == "\\":
                        self.pos += 1
                    elif text[self.pos] == "\n":
                        self.line += 1
                    self.pos += 1
            elif c == "(":
                depth += 1
            elif c == ")":
                if depth == 0:
                    inner = text[start:self.pos]
                    self.pos += 1
                    return inner
                depth -= 1
            self.pos += 1
        self.error("unbalanced '('")

    def rest_of_line(self):
        """A value: up to the end of the line, '\\' + newline continues it."""
        text = self.text
        out = []
        while self.pos < len(text):
            c = text[self.pos]
            if c == "\\" and self.peek(2) == "\\\n":
                out.append(" ")
                self.pos += 2
                self.line += 1
                continue
            if c == "\n":
                break
            out.append(c)
            self.pos += 1
        return "".join(out).strip()

    # -- items ----------------------------------------------------------

    def block(self):
        self.expect("{")
        items = self.items(closing=True)
        self.expect("}")
        return items

    def items(self, closing):
        out = []
        while True:
            self.skip_ws()
            if self.pos >= len(self.text):
                if closing:
                    self.error("missing '}'")
                return out
            if self.peek() == "}":
                if not closing:
                    self.error("unexpected '}'")
                return out
            out.append(self.item())

    def item(self):
        line = self.line
        if self.peek() == "@":
            self.pos += 1
            word = self.name()
            if word != "import":
                self.error("unknown directive @%s" % word)
            self.skip_ws()
            if self.peek() != '"':
                self.error("expected a string after @import")
            self.pos += 1
            end = self.text.index('"', self.pos)
            path = self.text[self.pos:end]
            self.pos = end + 1
            return Import(path, line)
        if self.peek() == ".":
            self.pos += 1
            name = "." + self.name()
            return self.assign(name, line)
        name = self.name()
        if name == "macro":
            mname = self.name()
            self.expect("(")
            params = self.balanced()
            return Macro(mname, params, self.block(), line)
        if name == "module":
            mname = self.name()
            self.skip_ws()
            base = ""
            if self.peek() == ":":
                self.pos += 1
                base = self.name()
            return Module(mname, base, self.block(), line)
        if name == "multimodule":
            mname = self.name()
            return MultiModule(mname, self.block(), line)
        if name == "when":
            return self.when_chain(line)
        if name == "select":
            return self.select(line)
        if name == "foreach":
            self.expect("(")
            head = self.balanced()
            var, _, items = head.partition(":")
            return Foreach(var.strip(), items.strip(), self.block(), line)
        if name in ("elsewhen", "otherwise"):
            self.error("%s without when" % name)
        self.skip_ws()
        c = self.peek()
        if c == "(":
            return self.call(name, line)
        return self.assign(name, line)

    def when_chain(self, line):
        self.expect("(")
        branches = [(self.balanced().strip(), self.block())]
        otherwise = []
        while True:
            save = (self.pos, self.line)
            self.skip_ws()
            start = self.pos
            word = ""
            if self.peek().isalpha():
                word = self.name()
            if word == "elsewhen":
                self.expect("(")
                branches.append((self.balanced().strip(), self.block()))
            elif word == "otherwise":
                otherwise = self.block()
                break
            else:
                self.pos, self.line = save
                break
        return When(branches, otherwise, line)

    def select(self, line):
        self.expect("(")
        expr = self.balanced().strip()
        self.expect("{")
        cases = []
        while True:
            self.skip_ws()
            if self.peek() == "}":
                self.pos += 1
                return Select(expr, cases, line)
            labels = []
            while True:
                self.skip_ws()
                if self.peek() == '"':
                    self.pos += 1
                    end = self.text.index('"', self.pos)
                    labels.append(self.text[self.pos:end])
                    self.pos = end + 1
                else:
                    word = self.name()
                    if word != "default":
                        self.error("expected a string or default in select, got %s" % word)
                    labels.append(word)
                self.skip_ws()
                if self.peek() == "|":
                    self.pos += 1
                    continue
                break
            self.expect("?")
            cases.append((labels, self.block()))

    def call(self, name, line):
        self.expect("(")
        inner_line = self.line
        inner = self.balanced()
        del inner_line
        return ConfCall(name, split_args(inner), line)

    def assign(self, name, line):
        self.skip_ws_inline()
        if self.text.startswith("+=", self.pos):
            op = "+="
            self.pos += 2
        elif self.peek() == "=":
            op = "="
            self.pos += 1
        else:
            self.error("expected '=', '+=' or '(' after %s, got %r" % (name, self.text[self.pos:self.pos + 30]))
        return Assign(name, op, self.rest_of_line(), line)

    def skip_ws_inline(self):
        while self.pos < len(self.text) and self.text[self.pos] in " \t":
            self.pos += 1


def split_args(inner):
    """The arguments of a conf call: whitespace-separated at depth 0; a
    $MACRO(a b) call, a ${...} reference and a quoted part stay inside one
    word; a word that is wholly quoted is a quoted Value."""
    args = []
    cur = []
    depth = 0
    i = 0
    n = len(inner)
    while i < n:
        c = inner[i]
        if c == "\\" and i + 1 < n:
            cur.append(inner[i:i + 2])
            i += 2
            continue
        if c == '"':
            j = i + 1
            while j < n and inner[j] != '"':
                j += 2 if inner[j] == "\\" else 1
            cur.append(inner[i:j + 1])
            i = j + 1
            continue
        if c in "({":
            depth += 1
        elif c in ")}":
            depth -= 1
        elif c.isspace() and depth == 0:
            if cur:
                args.append("".join(cur))
                cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    if cur:
        args.append("".join(cur))
    out = []
    for a in args:
        if len(a) >= 2 and a[0] == '"' and a[-1] == '"' and '"' not in a[1:-1]:
            out.append(Value(a[1:-1], True))
        else:
            out.append(Value(a))
    return out


def parse(text, path="<conf>"):
    p = _Parser(text, path)
    return ConfFile(path, p.items(closing=False))


def parse_file(path, display=None):
    with open(path, encoding="utf-8") as f:
        return parse(f.read(), display or path)
