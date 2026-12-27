"""Whether what a Python file puts into a SQL string can hold a quote at all.

A table or a column can't be a bind parameter, so careful code puts it into
the query as text: a constant from the same file, a number, a row of `?`, or a
value that a helper has quoted. The SQL rule (patterns.py) judges one line and
can't tell those from a user's input. With the whole file parsed, this can:
each value is followed to where it comes from, and only one that ends in
nothing but these counts as fixed:

- constants of the file, and what's made of them (`", ".join(COLUMNS)`),
- numbers: `int(x)`, `len(x)`, `{x:d}`, a parameter annotated `int` of a
  function that only this file calls,
- a value with its quotes doubled between two quotes,
  `"'" + x.replace("'", "''") + "'"`, in a file that imports a driver whose
  strings have no backslash escapes.

Whatever it can't follow (an attribute, an import, a public function's
parameter, a name that is bound in a way not listed here) isn't fixed, and
keeps its finding. Nothing is run.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator
from typing import NamedTuple

# What a value can be, from worst to best. A quoted one is safe only whole, and outside other quotes.
UNKNOWN, QUOTED, FIXED = 0, 1, 2

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCTIONS, ast.Lambda, ast.ClassDef, ast.Module)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NUMBERS = {"int", "float", "bool", "len"}  # they give a number, or raise, whatever they get
_PURE = {"str", "repr", "min", "max", "sum", "abs", "round", "sorted", "reversed", "list", "tuple", "set", "frozenset", "dict",
         "range", "enumerate", "zip"}  # made of what they get, and they don't change it
_READERS = _NUMBERS | _PURE | {"any", "all", "print", "isinstance", "iter", "next"}
_ADDERS = {"append": 0, "add": 0, "extend": 0, "insert": 1}  # which argument goes into the list
_READS = {"items", "keys", "values", "get", "copy", "index", "count", "pop", "remove", "discard", "clear", "sort", "reverse"}
_LOGS = {"debug", "info", "warning", "error", "exception", "critical", "log", "print"}
# A format spec or a `%` conversion that only a number gets through: a string raises.
_NUMBER_SPEC = re.compile(r"[-+ #0-9,_.<>=^]*[bdeEfFgGoxX%]")
_CONVERSION = re.compile(r"%(?:\(\w*\))?[-+ #0-9.*]*(.)", re.DOTALL)
# Drivers of databases where '' is the only way to put a quote in a string. In MySQL `\'` is one too, and doubling isn't enough.
_PLAIN_STRINGS = {"sqlite3", "aiosqlite", "duckdb", "psycopg", "psycopg2", "asyncpg", "pg8000"}
_BACKSLASHES = {"MySQLdb", "pymysql", "aiomysql", "asyncmy", "mysql", "mariadb"}
_OPENS = re.compile(r"(?:^|[^\w'])'$")  # not `E'`, whose backslashes count in Postgres


class _Part(NamedTuple):
    """What unpacking gives one name: the value at a place of `of`."""
    of: ast.AST
    at: int


class Values:
    """The values in one parsed file. Each answer is worked out once."""

    def __init__(self, tree: ast.Module):
        self.tree = tree
        self.parents: dict[ast.AST, ast.AST] = {}
        self.uses: dict[str, list[ast.Name]] = {}
        # Per scope, what binds each name: ("value", expr), ("items", expr) for a name that gets a part of it,
        # ("param", arg), ("def", function), or ("unknown", node).
        self.bound: dict[ast.AST, dict[str, list[tuple[str, ast.AST]]]] = {}
        self.rebound: set[str] = set()  # by a `global` or `nonlocal`: any function can change it
        self._nodes: dict[ast.AST, int] = {}
        self._names: dict[tuple[ast.AST, str], int] = {}
        modules: set[str] = set()
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
        for node in ast.walk(tree):
            self._bind(node)
            if isinstance(node, ast.Name):
                self.uses.setdefault(node.id, []).append(node)
            elif isinstance(node, ast.Import):
                modules.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                modules.add((node.module or "").split(".")[0])
        self.doubling = bool(modules & _PLAIN_STRINGS) and not modules & _BACKSLASHES

    def fixed_on(self, number: int, is_sql: Callable[[str], bool]) -> bool:
        """Whether every SQL string that's put together on this line has only fixed or quoted values in it."""
        found = [self._whole(node) for node in self._built(number, is_sql)]
        return bool(found) and all(self.level(node) and self._stays(node) for node in found)

    # ── the strings a line builds ────────────────────────────────────────

    def _built(self, number: int, is_sql: Callable[[str], bool]) -> Iterator[ast.AST]:
        stack: list[ast.AST] = [self.tree]
        while stack:
            node = stack.pop()
            if isinstance(node, ast.stmt) and not node.lineno <= number <= (node.end_lineno or node.lineno):
                continue
            if self._builds(node) and node.lineno <= number <= node.end_lineno and is_sql(_text(node)):
                yield node
            else:
                stack.extend(ast.iter_child_nodes(node))

    @staticmethod
    def _builds(node: ast.AST) -> bool:
        if isinstance(node, ast.JoinedStr):
            return any(isinstance(part, ast.FormattedValue) for part in node.values)
        return bool(_text(node)) and (isinstance(node, ast.BinOp) or _is_call_of(node, "format"))

    def _whole(self, node: ast.AST) -> ast.AST:
        """The largest string this one is a part of."""
        while True:
            parent = self.parents.get(outer := self._holder(node))
            if not (isinstance(parent, (ast.FormattedValue, ast.JoinedStr, ast.IfExp)) or _joins(parent) or _is_call_of(parent, "format", "join")
                    or isinstance(parent, ast.Attribute) and _is_call_of(self.parents.get(parent), "format")):
                return node
            node = parent if parent is not None else outer

    def _holder(self, node: ast.AST) -> ast.AST:
        """The list, tuple or argument a string is written in, or the string itself."""
        while isinstance(parent := self.parents.get(node), (ast.List, ast.Tuple, ast.Set, ast.ListComp, ast.GeneratorExp, ast.keyword, ast.Starred)):
            node = parent
        return node

    def _stays(self, node: ast.AST) -> bool:
        """Whether nothing unknown is added to the string later, by the name it's given or the list it's put in:
        `query = f"SELECT * FROM {TABLE}"` and then `query += " WHERE id = " + user_id`."""
        parent = self.parents.get(self._holder(node))
        if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
        elif isinstance(parent, ast.Call) and isinstance(parent.func, ast.Attribute) and parent.func.attr in _ADDERS:
            targets = [parent.func.value]
        else:
            return True
        for target in targets:
            if not isinstance(target, ast.Name) or not self._name(target):
                return False
            for use in self._within(self._scope(target), target.id):
                whole = self._whole(use)
                if whole is not use and not self._logged(whole) and not self.level(whole):
                    return False
        return True

    def _logged(self, node: ast.AST) -> bool:
        call = self.parents.get(node)
        if not isinstance(call, ast.Call):
            return False
        name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
        return name in _LOGS or isinstance(self.parents.get(call), ast.Raise)

    # ── what an expression can hold ──────────────────────────────────────

    def level(self, node: ast.AST | None) -> int:
        if node is None:
            return UNKNOWN
        if node not in self._nodes:
            self._nodes[node] = UNKNOWN  # for a value that depends on itself
            self._nodes[node] = self._level(node)
        return self._nodes[node]

    def _all(self, nodes: list[ast.expr | None]) -> int:
        return min(map(self.level, nodes), default=FIXED)

    def _level(self, node: ast.AST) -> int:
        if isinstance(node, (ast.Constant, ast.Compare)) or isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return FIXED
        if isinstance(node, ast.Name):
            return self._name(node)
        if isinstance(node, ast.JoinedStr) or isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._joined(_pieces(node))
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Mod) and _only_numbers(node.left):
                return FIXED
            return _if_fixed(self._all([node.left, node.right]))
        if isinstance(node, ast.IfExp):
            return self._all([node.body, node.orelse])
        if isinstance(node, (ast.BoolOp, ast.Tuple, ast.List, ast.Set)):
            return self._all(node.values if isinstance(node, ast.BoolOp) else node.elts)
        if isinstance(node, ast.Dict):  # a None key is a `**other`
            return _if_fixed(self._all([key for key in node.keys if key is not None] + node.values))
        if isinstance(node, (ast.UnaryOp, ast.Subscript, ast.Starred)):  # any part of a constant is one
            return _if_fixed(self.level(node.operand if isinstance(node, ast.UnaryOp) else node.value))
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return self.level(node.elt)
        if isinstance(node, ast.NamedExpr):
            return self.level(node.value)
        return self._call(node) if isinstance(node, ast.Call) else UNKNOWN

    def _joined(self, pieces: list[str | ast.expr]) -> int:
        """A string put together from text and values, in order."""
        text, level = "", FIXED
        for at, piece in enumerate(pieces):
            if isinstance(piece, str):
                text += piece
                continue
            value, plain = piece, True
            if isinstance(piece, ast.FormattedValue):
                value, plain = piece.value, piece.format_spec is None and piece.conversion in (-1, ord("s"))
                if piece.conversion == -1 and piece.format_spec is not None and _NUMBER_SPEC.fullmatch(_text(piece.format_spec)):
                    continue
                if piece.format_spec is not None and self.level(piece.format_spec) != FIXED:
                    return UNKNOWN
            after = pieces[at + 1] if at + 1 < len(pieces) else ""
            if plain and self.doubling and _doubled(value) and _OPENS.search(text) and not _open(text[:-1]) \
                    and isinstance(after, str) and after.startswith("'"):
                level = min(level, QUOTED)
                continue
            found = self.level(value)
            if found == UNKNOWN or found == QUOTED and (not plain or _open(text)):
                return UNKNOWN
            level = min(level, found)
        return level

    def _call(self, call: ast.Call) -> int:
        given = [*call.args, *(keyword.value for keyword in call.keywords)]
        if isinstance(call.func, ast.Attribute):
            if self.level(call.func.value) != FIXED:
                return UNKNOWN
            if call.func.attr == "join":
                return self._all(given)
            # A lookup in a constant gives a constant, whatever is looked up: `ORDERS.get(order, "id")`.
            return _if_fixed(self._all(given[1:] if call.func.attr == "get" else given))
        if not isinstance(call.func, ast.Name):
            return UNKNOWN
        scope, _ = self._lookup(call.func)
        if scope is None and call.func.id in _NUMBERS:
            return FIXED
        if scope is None and call.func.id in _PURE:
            return _if_fixed(self._all(given))
        function = self._function(call.func)
        return self._all([n.value for n in _own(function) if isinstance(n, ast.Return) and n.value is not None]) if function else UNKNOWN

    def _function(self, name: ast.Name) -> ast.FunctionDef | None:
        """The function of this file that a name calls, when what it returns is what the call gives."""
        _, bound = self._lookup(name)
        if len(bound) != 1 or bound[0][0] != "def" or name.id in self.rebound:
            return None
        function = bound[0][1]
        plain = isinstance(function, ast.FunctionDef) and not function.decorator_list
        return function if plain and not any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in _own(function)) else None

    # ── names ────────────────────────────────────────────────────────────

    def _name(self, name: ast.Name) -> int:
        node: ast.AST = name
        while node in self.parents and not isinstance(node, _SCOPES):
            node = self.parents[node]
            if isinstance(node, _COMPREHENSIONS):
                for part in node.generators:
                    if name.id in _names(part.target):
                        return UNKNOWN if part.is_async else _if_fixed(self.level(part.iter))
        scope, bound = self._lookup(name)
        if scope is None or name.id in self.rebound:
            return UNKNOWN
        key = (scope, name.id)
        if key not in self._names:
            self._names[key] = UNKNOWN
            self._names[key] = min(min(self._binding(scope, kind, value) for kind, value in bound), self._changes(scope, name.id, bound))
        return self._names[key]

    def _binding(self, scope: ast.AST, kind: str, value: ast.AST) -> int:
        if kind == "value":
            return self.level(value)
        if kind == "items":
            return self._part(value) if isinstance(value, _Part) else _if_fixed(self.level(value))
        return self._param(scope, value) if kind == "param" else UNKNOWN

    def _part(self, part: _Part) -> int:
        """One place of a tuple, or of the tuples that a function of this file returns."""
        whole: list[ast.AST | None] = [part.of]
        if isinstance(part.of, ast.Call) and isinstance(part.of.func, ast.Name) and (function := self._function(part.of.func)):
            whole = [node.value for node in _own(function) if isinstance(node, ast.Return)]
        if whole and all(isinstance(node, ast.Tuple) and part.at < len(node.elts) and not any(isinstance(e, ast.Starred) for e in node.elts)
                         for node in whole):
            return self._all([node.elts[part.at] for node in whole])
        return _if_fixed(self.level(part.of))

    def _changes(self, scope: ast.AST, name: str, bound: list[tuple[str, ast.AST]]) -> int:
        """What's added to the list, set or dict this name holds. One that goes where it can't be followed isn't fixed."""
        if all(kind == "items" or (_is_number(value.annotation) if kind == "param" else _immutable(value)) for kind, value in bound):
            return FIXED
        level = FIXED
        for use in self._within(scope, name):
            parent = self.parents[use]
            outer = self.parents.get(parent)
            while isinstance(parent, ast.BoolOp):
                parent, outer = outer, self.parents.get(outer)
            if isinstance(use.ctx, ast.Store) or isinstance(parent, (ast.FormattedValue, ast.Compare, ast.UnaryOp, ast.BinOp, ast.Starred,
                                                                     ast.If, ast.While, ast.For, ast.comprehension, ast.Return)):
                continue
            if isinstance(parent, ast.IfExp) and use not in (parent.body, parent.orelse):
                continue
            if isinstance(parent, ast.Attribute) and isinstance(outer, ast.Call) and outer.func is parent:
                at = _ADDERS.get(parent.attr)
                if at is not None and len(outer.args) == at + 1 and not outer.keywords:
                    level = min(level, self.level(outer.args[at]))
                    continue
                if parent.attr in _READS and not isinstance(self.parents.get(outer), ast.Attribute):
                    continue
            if isinstance(parent, ast.Subscript) and use is parent.value and isinstance(parent.ctx, ast.Load) and not isinstance(outer, ast.Attribute):
                continue
            if isinstance(parent, ast.Call) and (getattr(parent.func, "id", "") in _READERS or getattr(parent.func, "attr", "") == "join"):
                continue
            return UNKNOWN
        return level

    def _param(self, function: ast.AST, param: ast.AST) -> int:
        """A parameter is what its calls pass, when this file has them all: the function is inside another one, or its name
        starts with `_`, and it's only ever called. Otherwise a number, if such a function's parameter is annotated as one."""
        outside = self._scope(self.parents[function]) if function in self.parents else None
        if (not isinstance(function, _FUNCTIONS) or function.decorator_list or isinstance(outside, ast.ClassDef)
                or isinstance(outside, ast.Module) and (not function.name.startswith("_") or function.name.startswith("__"))):
            return UNKNOWN
        spec = function.args
        if _is_number(param.annotation):
            return FIXED
        placed = [*spec.posonlyargs, *spec.args]
        if param not in placed and param not in spec.kwonlyargs:
            return UNKNOWN  # *args, **kwargs
        defaults = dict(zip(reversed(placed), reversed(spec.defaults))) | dict(zip(spec.kwonlyargs, spec.kw_defaults))
        given: list[ast.expr | None] = []
        for use in self._within(outside, function.name):
            call = self.parents[use]
            if not isinstance(call, ast.Call) or call.func is not use or any(isinstance(a, ast.Starred) for a in call.args) \
                    or any(keyword.arg is None for keyword in call.keywords):
                return UNKNOWN
            at = placed.index(param) if param in placed else len(call.args)
            named = [keyword.value for keyword in call.keywords if keyword.arg == param.arg]
            given.append(call.args[at] if at < len(call.args) else named[0] if named else defaults.get(param))
        return self._all(given) if given else UNKNOWN

    def _scope(self, node: ast.AST) -> ast.AST:
        while not isinstance(node, _SCOPES):
            node = self.parents[node]
        return node

    def _lookup(self, name: ast.Name) -> tuple[ast.AST | None, list[tuple[str, ast.AST]]]:
        """The scope a name is bound in, and what binds it there. None: a builtin, or nothing in this file."""
        scope = first = self._scope(name)
        while True:
            bound = self.bound.get(scope, {}).get(name.id)
            if bound and (scope is first or not isinstance(scope, ast.ClassDef)):  # a method doesn't see its class's names
                return scope, bound
            if scope not in self.parents:
                return None, []
            scope = self._scope(self.parents[scope])

    def _within(self, scope: ast.AST, name: str) -> Iterator[ast.Name]:
        for use in self.uses.get(name, []):
            node: ast.AST | None = use
            while node is not None and node is not scope:
                node = self.parents.get(node)
            if node is scope:
                yield use

    def _bind(self, node: ast.AST) -> None:
        pairs: list[tuple[str, str, ast.AST]] = []
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    pairs += [(target.id, "value", node.value)] if node.value is not None else []
                elif isinstance(target, (ast.Tuple, ast.List)):
                    if all(isinstance(part, ast.Name) for part in target.elts):  # `where, params = _filters(query)`
                        pairs += [(part.id, "items", _Part(node.value, at)) for at, part in enumerate(target.elts)]
                    else:
                        pairs += [(name, "items", node.value) for name in _names(target)]
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            pairs = [(name, "items" if isinstance(node, ast.For) else "unknown", node.iter) for name in _names(node.target)]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            pairs = [(name, "unknown", node) for item in node.items if item.optional_vars for name in _names(item.optional_vars)]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            pairs = [((alias.asname or alias.name).split(".")[0], "unknown", node) for alias in node.names]
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            pairs = [(node.name, "unknown", node)]
        elif isinstance(node, ast.MatchMapping) and node.rest:
            pairs = [(node.rest, "unknown", node)]
        elif isinstance(node, ast.Delete):
            pairs = [(name, "unknown", node) for target in node.targets for name in _names(target)]
        elif isinstance(node, ast.arg):
            pairs = [(node.arg, "param", node)]
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            self.rebound.update(node.names)
        elif isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            pairs = [(node.name, "unknown" if isinstance(node, ast.ClassDef) else "def", node)]
        if pairs:
            scope = self._scope(self.parents[node] if isinstance(node, _SCOPES) else node)
            for name, kind, value in pairs:
                self.bound.setdefault(scope, {}).setdefault(name, []).append((kind, value))


def _if_fixed(level: int) -> int:
    """For what takes a value apart: a quoted one can lose a quote in it."""
    return FIXED if level == FIXED else UNKNOWN


def _joins(node: ast.AST | None) -> bool:
    return isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod))


def _is_call_of(node: ast.AST | None, *methods: str) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in methods


def _pieces(node: ast.AST) -> list[str | ast.expr]:
    if isinstance(node, ast.JoinedStr):
        return [piece for value in node.values for piece in _pieces(value)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _pieces(node.left) + _pieces(node.right)
    return [node.value] if isinstance(node, ast.Constant) and isinstance(node.value, str) else [node]


def _text(node: ast.AST) -> str:
    """The text a string is put together with, `{}` for each value. Empty when there's no text in it."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _text(node.left)
    if _is_call_of(node, "format"):
        return _text(node.func.value)
    pieces = _pieces(node)
    if not any(isinstance(piece, str) for piece in pieces):
        return ""
    return "".join(piece if isinstance(piece, str) else "{}" for piece in pieces)


def _only_numbers(node: ast.AST) -> bool:
    """`"LIMIT %d OFFSET %d"`, whose values have to be numbers."""
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and all(c in "dioxXeEfFgG%" for c in _CONVERSION.findall(node.value))


def _doubled(node: ast.AST) -> bool:
    """`x.replace("'", "''")`"""
    return (_is_call_of(node, "replace") and not node.keywords
            and [getattr(arg, "value", None) for arg in node.args] == ["'", "''"])


def _open(text: str) -> bool:
    """Whether the text ends inside quotes, where a quoted value's own quotes would close them."""
    return any(text.count(quote) % 2 for quote in "'\"`")


def _immutable(node: ast.AST) -> bool:
    if isinstance(node, ast.IfExp):
        return _immutable(node.body) and _immutable(node.orelse)
    if isinstance(node, ast.Call):
        return (getattr(node.func, "id", "") in _NUMBERS | {"str", "repr", "tuple", "frozenset", "range"}
                or getattr(node.func, "attr", "") in ("join", "format", "replace", "strip", "lower", "upper"))
    if isinstance(node, ast.BinOp):  # a list can be put together with `+` and `*` too
        return _immutable(node.left) and _immutable(node.right)
    return isinstance(node, (ast.Constant, ast.JoinedStr, ast.Tuple, ast.Compare))


def _is_number(annotation: ast.AST | None) -> bool:
    """`int`, `float` or `bool`, or one of them or None."""
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        sides = [annotation.left, annotation.right]
        return any(map(_is_number, sides)) and all(_is_number(s) or isinstance(s, ast.Constant) and s.value is None for s in sides)
    if isinstance(annotation, ast.Subscript) and "Optional" in (getattr(annotation.value, "id", ""), getattr(annotation.value, "attr", "")):
        return _is_number(annotation.slice)
    return isinstance(annotation, ast.Name) and annotation.id in ("int", "float", "bool")


def _names(target: ast.AST) -> set[str]:
    return {node.id for node in ast.walk(target) if isinstance(node, ast.Name)}


def _own(function: ast.AST) -> Iterator[ast.AST]:
    """A function's nodes, without those of the functions and classes in it."""
    stack = list(function.body)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))
