"""Lexer and recursive-descent parser of the ya.make language.

The grammar, as ymake reads ya.make and ya.make.inc files:

    file       := statement*
    statement  := if_block | call
    if_block   := IF '(' cond ')' statement*
                  ( ELSEIF '(' cond ')' statement* )*
                  ( ELSE '(' ')' statement* )?
                  ENDIF '(' ')'
    call       := NAME '(' arg* ')'
    arg        := WORD | STRING          (a WORD may hold ${VAR} references)

    cond       := or_expr
    or_expr    := and_expr ( OR and_expr )*
    and_expr   := not_expr ( AND not_expr )*
    not_expr   := NOT not_expr | primary
    primary    := '(' cond ')'
                | DEFINED NAME
                | value ( ( '==' | '!=' | STREQUAL | MATCHES ) value )?
    value      := WORD | STRING

A `#` starts a comment up to the end of the line, except inside a string.
The arguments of a call may span lines; parentheses inside an argument must
be balanced (ymake's own rule), they stay part of the word.
"""

from dataclasses import dataclass, field


class ParseError(Exception):
    def __init__(self, path, line, message):
        super().__init__("%s:%d: %s" % (path, line, message))
        self.path = path
        self.line = line


# --- AST ------------------------------------------------------------------

@dataclass
class Call:
    name: str
    args: list
    line: int


@dataclass
class If:
    # [(cond, [statement])], the first is IF, the rest ELSEIF
    branches: list
    orelse: list
    line: int


@dataclass
class File:
    path: str
    body: list = field(default_factory=list)


# conditions
@dataclass
class Value:
    text: str
    quoted: bool = False


@dataclass
class Not:
    expr: object


@dataclass
class And:
    items: list


@dataclass
class Or:
    items: list


@dataclass
class Compare:
    op: str   # see _CondParser.OPERATORS
    lhs: Value
    rhs: Value


@dataclass
class Defined:
    name: str


# --- lexer ----------------------------------------------------------------

NAME, LPAR, RPAR, WORD, STRING = "NAME", "(", ")", "WORD", "STRING"


@dataclass
class Token:
    kind: str
    text: str
    line: int


def _is_name_char(c):
    return c.isalnum() or c == "_"


class Lexer:
    """Splits a ya.make text into the tokens of statements.

    At the top level a statement is NAME '(' ... ')'; inside the parentheses
    every whitespace-separated piece is a WORD or a STRING. The lexer keeps the
    nesting depth so that a ')' inside an argument (balanced) stays in the
    word, and only the closing one ends the call.
    """

    def __init__(self, text, path):
        self.text = text
        self.path = path
        self.pos = 0
        self.line = 1

    def error(self, message):
        raise ParseError(self.path, self.line, message)

    def _skip_space_and_comments(self):
        text = self.text
        while self.pos < len(text):
            c = text[self.pos]
            if c == "\n":
                self.line += 1
                self.pos += 1
            elif c in " \t\r\f\v":
                self.pos += 1
            elif c == "#":
                while self.pos < len(text) and text[self.pos] != "\n":
                    self.pos += 1
            else:
                break

    def _string(self):
        text = self.text
        start_line = self.line
        assert text[self.pos] == '"'
        self.pos += 1
        out = []
        while True:
            if self.pos >= len(text):
                raise ParseError(self.path, start_line, "unterminated string")
            c = text[self.pos]
            if c == "\\" and self.pos + 1 < len(text):
                nxt = text[self.pos + 1]
                if nxt == "\n":
                    self.line += 1
                out.append(c + nxt)
                self.pos += 2
                continue
            if c == '"':
                self.pos += 1
                return Token(STRING, "".join(out), start_line)
            if c == "\n":
                self.line += 1
            out.append(c)
            self.pos += 1

    def _word(self):
        """A word inside the arguments: up to whitespace, or a ')' that would
        close the call. Balanced parentheses and ${...} stay inside; a quoted
        part glued to the word (-DX="a b") stays inside too."""
        text = self.text
        start = self.pos
        start_line = self.line
        depth = 0
        while self.pos < len(text):
            c = text[self.pos]
            if c in " \t\r\n\f\v":
                break
            if c == "#" and self.pos == start:
                break
            if c == "\\" and self.pos + 1 < len(text):
                # an escaped character (\" \( \ ) is part of the word
                if text[self.pos + 1] == "\n":
                    self.line += 1
                self.pos += 2
                continue
            if c == "$" and self.pos + 1 < len(text) and text[self.pos + 1] == "{":
                end = text.find("}", self.pos)
                if end < 0:
                    self.error("unterminated ${")
                self.pos = end + 1
                continue
            if c == '"':
                # a quoted piece inside a word: keep it verbatim
                end = self.pos + 1
                while end < len(text) and text[end] != '"':
                    if text[end] == "\\":
                        end += 1
                    if end < len(text) and text[end] == "\n":
                        self.line += 1
                    end += 1
                if end >= len(text):
                    self.error("unterminated string in a word")
                self.pos = end + 1
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                if depth == 0:
                    break
                depth -= 1
            self.pos += 1
        return Token(WORD, text[start:self.pos], start_line)

    def tokens(self):
        """Yields the tokens of the whole file."""
        text = self.text
        while True:
            self._skip_space_and_comments()
            if self.pos >= len(text):
                return
            c = text[self.pos]
            if not (c.isalpha() or c == "_"):
                self.error("expected a macro name, got %r" % text[self.pos:self.pos + 20])
            start = self.pos
            while self.pos < len(text) and _is_name_char(text[self.pos]):
                self.pos += 1
            yield Token(NAME, text[start:self.pos], self.line)
            self._skip_space_and_comments()
            if self.pos >= len(text) or text[self.pos] != "(":
                self.error("expected '(' after %s" % text[start:self.pos])
            yield Token(LPAR, "(", self.line)
            self.pos += 1
            # the arguments
            while True:
                self._skip_space_and_comments()
                if self.pos >= len(text):
                    self.error("unterminated arguments of %s" % text[start:start + 40])
                c = text[self.pos]
                if c == ")":
                    yield Token(RPAR, ")", self.line)
                    self.pos += 1
                    break
                if c == '"':
                    yield self._string()
                else:
                    tok = self._word()
                    if not tok.text:
                        self.error("empty argument")
                    yield tok


# --- parser ---------------------------------------------------------------

@dataclass
class RawCall:
    name: str
    args: list   # [Token]
    line: int


def _calls(text, path):
    """Groups the token stream into calls NAME ( args )."""
    toks = Lexer(text, path).tokens()
    for tok in toks:
        assert tok.kind == NAME
        lpar = next(toks)
        assert lpar.kind == LPAR
        args = []
        for a in toks:
            if a.kind == RPAR:
                break
            args.append(a)
        yield RawCall(tok.text, args, tok.line)


class _CondParser:
    """Recursive descent over the argument tokens of IF/ELSEIF."""

    OPERATORS = {"==", "!=", "<", "<=", ">", ">=", "STREQUAL", "MATCHES", "GREATER", "LESS", "VERSION_GREATER", "VERSION_LESS"}
    KEYWORDS = {"AND", "OR", "NOT", "DEFINED"} | OPERATORS

    def __init__(self, toks, path, line):
        self.toks = self._split(toks)
        self.i = 0
        self.path = path
        self.line = line

    @staticmethod
    def _split(toks):
        # '(' and ')' glued to words ("(OS_LINUX" or "X)") are separate
        # tokens of the condition; the lexer kept them in the words
        out = []
        for t in toks:
            if t.kind == STRING:
                out.append(t)
                continue
            text = t.text
            pre = []
            while text.startswith("(") and not text.startswith("(${"):
                pre.append(Token(LPAR, "(", t.line))
                text = text[1:]
            post = []
            while text.endswith(")") and text.count("(") < text.count(")"):
                post.append(Token(RPAR, ")", t.line))
                text = text[:-1]
            out.extend(pre)
            if text:
                out.append(Token(WORD, text, t.line))
            out.extend(post)
        return out

    def error(self, message):
        raise ParseError(self.path, self.line, "condition: " + message)

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self):
        t = self.peek()
        if t is None:
            self.error("unexpected end")
        self.i += 1
        return t

    def word_is(self, t, *texts):
        return t is not None and t.kind == WORD and t.text in texts

    def parse(self):
        expr = self.or_expr()
        if self.peek() is not None:
            self.error("unexpected %r" % self.peek().text)
        return expr

    def or_expr(self):
        items = [self.and_expr()]
        while self.word_is(self.peek(), "OR"):
            self.take()
            items.append(self.and_expr())
        return items[0] if len(items) == 1 else Or(items)

    def and_expr(self):
        items = [self.not_expr()]
        while self.word_is(self.peek(), "AND"):
            self.take()
            items.append(self.not_expr())
        return items[0] if len(items) == 1 else And(items)

    def not_expr(self):
        if self.word_is(self.peek(), "NOT"):
            self.take()
            return Not(self.not_expr())
        return self.primary()

    def value(self):
        t = self.take()
        if t.kind == STRING:
            return Value(t.text, True)
        if t.kind == WORD and t.text not in self.KEYWORDS:
            return Value(t.text)
        self.error("expected a value, got %r" % t.text)

    def primary(self):
        t = self.peek()
        if t is not None and t.kind == LPAR:
            self.take()
            expr = self.or_expr()
            t = self.take()
            if t.kind != RPAR:
                self.error("expected ')'")
            return expr
        if self.word_is(t, "DEFINED"):
            self.take()
            return Defined(self.value().text)
        lhs = self.value()
        t = self.peek()
        if t is not None and t.kind == WORD and t.text in self.OPERATORS:
            self.take()
            return Compare(t.text, lhs, self.value())
        return lhs


def parse_condition(toks, path="<cond>", line=0):
    if not toks:
        raise ParseError(path, line, "empty condition")
    return _CondParser(toks, path, line).parse()


def parse(text, path="<string>"):
    """Parses a ya.make text into a File."""
    calls = list(_calls(text, path))
    pos = 0

    def block(stop):
        nonlocal pos
        body = []
        while pos < len(calls):
            c = calls[pos]
            if c.name in stop:
                return body
            pos += 1
            if c.name == "IF":
                body.append(if_block(c))
            elif c.name in ("ELSEIF", "ELSE", "ENDIF"):
                raise ParseError(path, c.line, "%s without IF" % c.name)
            else:
                body.append(Call(c.name, [_arg(a) for a in c.args], c.line))
        if stop:
            raise ParseError(path, calls[-1].line if calls else 0,
                             "missing %s" % "/".join(sorted(stop)))
        return body

    def if_block(start):
        nonlocal pos
        branches = [(parse_condition(start.args, path, start.line), block({"ELSEIF", "ELSE", "ENDIF"}))]
        orelse = []
        while True:
            c = calls[pos]
            pos += 1
            if c.name == "ELSEIF":
                branches.append((parse_condition(c.args, path, c.line), block({"ELSEIF", "ELSE", "ENDIF"})))
            elif c.name == "ELSE":
                orelse = block({"ENDIF"})
            elif c.name == "ENDIF":
                return If(branches, orelse, start.line)

    return File(path, block(set()))


def _arg(tok):
    # a STRING keeps its quotes off; the evaluator knows it was quoted
    return Value(tok.text, tok.kind == STRING)


def parse_file(path, display=None):
    with open(path, encoding="utf-8-sig", errors="surrogateescape") as f:
        return parse(f.read(), display or path)
