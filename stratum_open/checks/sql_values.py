"""Whether what a Python file puts into a SQL string can hold a quote at all.

A table or a column can't be a bind parameter, so careful code puts it into
the query as text: a constant from the same file, a number, a row of `?`, or a
value that a helper has quoted. The SQL rule (patterns.py) judges one line and
can't tell those from a user's input. With the whole file parsed, this can:
each value is followed to where it comes from, and only one that ends in
nothing but these counts as fixed:

- constants of the file, and what's made of them (`", ".join(COLUMNS)`),
- numbers: `int(x)`, `len(x)`, `{x:d}`,
- a value with its quotes doubled between two quotes,
  `"'" + x.replace("'", "''") + "'"`, or a name that has the same done with
  `"`, in a file that imports a driver whose strings have no backslash escapes.

A parameter is what this file calls its function with, when the function is
inside another one or its name starts with `_`. Then the query is followed to
where it goes, since a fixed start can still get something else added to it:
through the names, lists and functions of this file, until a call runs it
(`execute`) or logs it.

Whatever it can't follow (an attribute, an import, a public function's
parameter, a name that is bound in a way not listed here, a call it doesn't
know) isn't fixed, and keeps its finding. Nothing is run.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable
from typing import NamedTuple

# What a value can be or hold. None of these: only text and numbers that the file fixes.
LIST = 1  # a list, set, dict or generator of those, which can still get more
MARKS = 2  # a quote or a comment sign, so a string can start or end in it
QUOTED = 4  # a value between quotes, with its own doubled: safe only whole, and outside other quotes
UNKNOWN = 8

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCTIONS, ast.Lambda, ast.ClassDef, ast.Module)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NUMBERS = {"int", "float", "bool", "len"}  # they give a number, or raise, whatever they get
_PICKS = {"str", "repr", "min", "max", "sum", "abs", "round"}  # made of what they get, and they don't change it
_LISTS = {"sorted", "reversed", "list", "tuple", "set", "frozenset", "dict", "range", "enumerate", "zip"}  # as above, and new
_READERS = _NUMBERS | _LISTS | {"str", "repr", "any", "all", "isinstance", "iter", "next"}
_ADDERS = {"append": 0, "add": 0, "extend": 0, "insert": 1}  # which argument goes into the list
_READS = {"items", "keys", "values", "get", "copy", "index", "count", "pop", "remove", "discard", "clear", "sort", "reverse"}
_TRIMS = {"strip", "lstrip", "rstrip", "lower", "upper"}
_FILLS = {"join", "format", "replace"}  # methods that put what they get into a text
# Calls that send a query off. What they give back is rows, not the query.
_RUNS = re.compile(r"(?:\w+_)?execute(?:many|script|_\w+)?|run(?:_query|_sql)?|query|sql|raw|fetch(?:_?(?:all|one|row|val|many))?|read_sql(?:_query)?")
_SAME = {"text", "dedent"}  # calls that give their text back as it is
_LOGS = {"debug", "info", "warning", "error", "exception", "critical", "log", "print"}
MAX_FOLLOWED = 20  # functions of one name, and parameters and returns of one: more would only be slow
_OPEN = {"*", "globals", "locals", "vars", "exec"}  # with these, a name can change, or be read, where nothing says so
# A format spec or a `%` conversion that only a number gets through: a string raises.
_NUMBER_SPEC = re.compile(r"[-+ #0-9,_.<>=^]*[bdeEfFgGoxX%]")
_CONVERSION = re.compile(r"%(?:\(\w*\))?[-+ #0-9.*]*(.)", re.DOTALL)
# Drivers of databases where '' is the only way to put a quote in a string. In the others `\'` is one too, and doubling isn't
# enough. A file that names one of those, or a library that can be on any database, may well send its SQL there.
_PLAIN_STRINGS = {"sqlite3", "aiosqlite", "duckdb", "psycopg", "psycopg2", "asyncpg", "pg8000"}
_BACKSLASHES = re.compile(r"(?i)mysql|maria_?db|asyncmy|clickhouse|snowflake|bigquery|databricks|redshift|spark|pyhive|odbc|sqlalchemy|django|peewee")
_OPENS = re.compile(r"""(?:^|[^\w'"])['"]$""")  # not `E'`, whose backslashes count in Postgres
# A comment, a `$$` string, and a placeholder that the driver fills in even inside quotes.
_HIDES = re.compile(r"--|/\*|\$\w*\$|%[(s]|\b[eE]'")
_PASSES = (ast.Call, ast.Subscript, ast.List, ast.Tuple, ast.Set, ast.Dict, *_COMPREHENSIONS, ast.Starred, ast.keyword, ast.BoolOp, ast.IfExp, ast.Await)
_ENDS = (ast.Expr, ast.Compare, ast.UnaryOp, ast.If, ast.While, ast.Assert, ast.Raise)

_Place = tuple[ast.AST, str]  # a scope, and a name bound in it


class _Part(NamedTuple):
    """What unpacking gives one name: the value at a place of `of`."""
    of: ast.AST
    at: int


class Values:
    """The values in one parsed file. Each answer is worked out once."""

    def __init__(self, tree: ast.Module, text: str, is_sql: Callable[[str], bool]):
        self.parents: dict[ast.AST, ast.AST] = {}
        self.scopes: dict[ast.AST, ast.AST] = {}  # where each node's names are looked up first
        self.whole: dict[ast.AST, ast.AST] = {}  # the outermost f-string that each node is in
        self.names: dict[str, list[ast.Name]] = {}
        self.attributes: dict[str, list[ast.Attribute]] = {}
        self.functions: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]] = {}
        self.assigned: set[str] = set()  # attributes that the file gives a value, here or in a class
        # Per scope, what binds each name: ("value", statement), ("items", expr) for a name that gets a part of it,
        # ("part", _Part), ("param", arg), ("def", function), or ("unknown", node).
        self.bound: dict[ast.AST, dict[str, list[tuple[str, ast.AST]]]] = {}
        self.rebound: set[str] = set()  # by a `global` or `nonlocal`: any function can change it
        self.strings: dict[ast.AST, list[ast.AST]] = {}  # the SQL strings, by the f-string they're in, or themselves
        self.lines: dict[int, list[ast.AST]] = {}  # the keys of `strings` on each line
        self._verdicts: dict[ast.AST, bool] = {}  # by the keys of `strings`, some of which are on many lines
        self._levels: dict[ast.AST, int] = {}
        self._returns: dict[ast.AST, list[ast.AST | None]] = {}
        self._named: dict[tuple[ast.AST, str], int] = {}
        self._used: dict[str, dict[ast.AST | None, list[ast.AST]]] = {}
        self._after: dict[_Place, list[_Place] | None] = {}
        self._good: set[_Place] = set()
        modules: set[str] = set()
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
                self.scopes[child] = self._inside(node, child)
                if isinstance(node, ast.JoinedStr) or node in self.whole:
                    self.whole[child] = self.whole.get(node, node)
            self._bind(node)
            if isinstance(node, ast.Name):
                self.names.setdefault(node.id, []).append(node)
            elif isinstance(node, ast.Attribute):
                self.attributes.setdefault(node.attr, []).append(node)
                if isinstance(node.ctx, ast.Store):
                    self.assigned.add(node.attr)
            elif isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
                self.functions.setdefault(node.name, []).append(node)
            elif isinstance(node, ast.Import):
                modules.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                modules.update(((node.module or "").split(".")[0], *(alias.name for alias in node.names)))
            if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Call)) and not self._continues(node) and is_sql(_text(node)):
                self._place(node)
        self.open = not _OPEN.isdisjoint({*self.names, *self.bound.get(tree, ())})
        self.doubling = bool(modules & _PLAIN_STRINGS) and not _BACKSLASHES.search(text)

    def fixed_on(self, number: int) -> bool:
        """Whether every SQL string on this line has only fixed or quoted values in it, and gets no others later."""
        return not self.open and number in self.lines and all(map(self._fixed, self.lines[number]))

    def _fixed(self, whole: ast.AST) -> bool:
        if whole not in self._verdicts:
            self._verdicts[whole] = all(not self.level(node) & UNKNOWN and self._stays(node) for node in self.strings[whole])
        return self._verdicts[whole]

    def _continues(self, node: ast.AST) -> bool:
        """Whether a string is only a piece of the one around it."""
        parent = self.parents[node]
        return isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Add)

    def _place(self, node: ast.AST) -> None:
        whole = self.whole.get(node, node)  # Python 3.11 gives the parts inside an f-string the wrong places
        if whole not in self.strings:
            for number in range(whole.lineno, whole.end_lineno + 1):
                self.lines.setdefault(number, []).append(whole)
        self.strings.setdefault(whole, []).append(node)

    # ── where a string goes ──────────────────────────────────────────────

    def _stays(self, string: ast.AST) -> bool:
        """Whether nothing unknown is added to a string anywhere this file takes it: `query = f"SELECT * FROM {TABLE}"` and then
        `query += " WHERE id = " + user_id`. Only what's listed in `_onward` can be followed."""
        todo = self._onward(string)
        if todo is None:
            return False
        came: dict[_Place, _Place | None] = dict.fromkeys(todo)
        while todo:
            place: _Place | None = todo.pop()
            if place in self._good:
                continue
            if place not in self._after:
                self._after[place] = self._from(*place)
            after = self._after[place]
            if after is None:
                while place is not None:  # so are the names that lead here
                    self._after[place] = None
                    place = came[place]
                return False
            for new in after:
                if new not in came:
                    came[new] = place
                    todo.append(new)
        self._good.update(came)
        return True

    def _from(self, scope: ast.AST, name: str) -> list[_Place] | None:
        found: list[_Place] = []
        for use in [*self._uses(scope, name), *(self.attributes.get(name, ()) if isinstance(scope, ast.ClassDef) else ())]:
            onward = self._onward(use)
            if onward is None:
                return None
            found += onward
        return found

    def _onward(self, node: ast.AST) -> list[_Place] | None:
        """The names that hold a string, or a list with it, after this place. None when something unknown is added to it here, or
        when it goes where it can't be followed."""
        joined = False
        while True:
            parent = self.parents[node]
            if isinstance(parent, (ast.FormattedValue, ast.JoinedStr, ast.BinOp)):
                node, joined = parent, True
                continue
            if self._logged(node):
                return []
            if joined and self.level(node) & UNKNOWN:
                return None
            joined = False
            if isinstance(parent, ast.Attribute):
                call = self.parents[parent]
                if not isinstance(call, ast.Call) or call.func is not parent:
                    return None
                joined, parent = parent.attr not in _TRIMS, call
            elif isinstance(parent, ast.Call) and node is not parent.func:
                name = _callee(parent)
                if functions := self._called(parent.func):
                    return self._params(functions, parent, node)
                if _RUNS.fullmatch(name) and self._outside(parent.func):
                    return []
                if name in _ADDERS and isinstance(parent.func, ast.Attribute):
                    return self._places([parent.func.value])
                joined = name in _FILLS
                if not joined and name not in _SAME and not (name in _READERS | _PICKS and self._builtin(parent.func)):
                    return None
            elif not isinstance(parent, _PASSES) or isinstance(parent, ast.Subscript) and node is not parent.value:
                break
            node = parent
        if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            if isinstance(parent, ast.AugAssign) and self.level(parent.target) & UNKNOWN:
                return None
            return self._places(parent.targets if isinstance(parent, ast.Assign) else [parent.target])
        if isinstance(parent, (ast.For, ast.AsyncFor, ast.comprehension)):
            return self._places([parent.target])
        if isinstance(parent, ast.Return):
            function = self._scope(parent)
            return None if function.decorator_list or function.name.startswith("__") else [(self._scope(function), function.name)]
        return [] if isinstance(parent, _ENDS) else None

    def _places(self, targets: list[ast.expr]) -> list[_Place] | None:
        """The names that get a string. None for an attribute or an item of something."""
        found: list[_Place] = []
        for target in targets:
            if isinstance(target, (ast.Tuple, ast.List)):
                inner = self._places(target.elts)
                if inner is None:
                    return None
                found += inner
                continue
            scope = self._lookup(target)[0] if isinstance(target, ast.Name) else None
            if self._loose(scope, _id(target)):
                return None
            found.append((scope, target.id))
        return found

    def _called(self, func: ast.expr) -> list[ast.AST]:
        """What a call by this name can reach in this file, when that's a function or a class."""
        if not isinstance(func, ast.Name):
            return self.functions.get(_id(func), [])
        bound = [value for _, value in self._lookup(func)[1]]
        return bound if any(isinstance(value, (*_FUNCTIONS, ast.ClassDef)) for value in bound) else []

    def _outside(self, func: ast.expr) -> bool:
        """Whether what a call by this name reaches isn't from this file."""
        if isinstance(func, ast.Name):
            return all(isinstance(value, (ast.Import, ast.ImportFrom)) for _, value in self._lookup(func)[1])
        return _id(func) not in self.functions and _id(func) not in self.assigned

    def _params(self, functions: list[ast.AST], call: ast.Call, node: ast.AST) -> list[_Place] | None:
        """The parameter that gets this argument, in each of the functions that a call can reach."""
        found: list[_Place] = []
        owner = _id(getattr(call.func, "value", None))
        if len(functions) > MAX_FOLLOWED:
            return None
        for function in functions:
            method = isinstance(self._scope(function), ast.ClassDef)
            if (not isinstance(function, _FUNCTIONS) or function.decorator_list
                    or len(function.args.posonlyargs + function.args.args + function.args.kwonlyargs) > MAX_FOLLOWED
                    or method and (not owner or owner in self.functions or owner in ("cls", "__class__"))):  # `Db.run(db, query)`
                return None
            placed = [arg.arg for arg in (*function.args.posonlyargs, *function.args.args)][method:]
            given = dict(zip(call.args, placed))
            name = node.arg if isinstance(node, ast.keyword) else given.get(node)
            if name not in [*placed, *(arg.arg for arg in function.args.kwonlyargs)] or any(isinstance(arg, ast.Starred) for arg in given):
                return None
            found.append((function, name))
        return found

    def _logged(self, node: ast.AST) -> bool:
        """Whether a string only goes into a log or an error here."""
        call = self.parents[node]
        return isinstance(call, ast.Call) and (isinstance(self.parents[call], ast.Raise) or _callee(call) in _LOGS and self._outside(call.func)
                                               and all(keyword.arg != "file" for keyword in call.keywords))

    # ── what an expression can hold ──────────────────────────────────────

    def level(self, node: ast.AST | None) -> int:
        if node not in self._levels:
            self._levels[node] = UNKNOWN  # for a value that depends on itself
            self._levels[node] = self._level(node)
        return self._levels[node]

    def _all(self, nodes: Iterable[ast.AST | None]) -> int:
        return _together(map(self.level, nodes))

    def _level(self, node: ast.AST) -> int:
        if isinstance(node, ast.Constant):
            return _marks(str(node.value))
        if isinstance(node, ast.Name):
            return self._name(node)
        if (pieces := _pieces(node)) != [node]:
            return self._joined(pieces)
        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, ast.Mod):
                return _copy(self._all([node.left, node.right]))
            return self.level(node.left) if _only_numbers(node.left) else _part(self._all([node.left, node.right]))
        if isinstance(node, ast.IfExp):
            return self._all([node.body, node.orelse])
        if isinstance(node, ast.BoolOp):
            return self._all(node.values)
        if isinstance(node, ast.Tuple):
            return _held(self._all(node.elts))
        if isinstance(node, (ast.List, ast.Set)):
            return LIST | _held(self._all(node.elts))
        if isinstance(node, ast.Dict):  # a None key is a `**other`
            return LIST | _held(_together(_part(self.level(value)) if key is None else self._all([key, value])
                                          for key, value in zip(node.keys, node.values)))
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return LIST | _held(self.level(node.elt))
        if isinstance(node, (ast.Subscript, ast.Starred)):  # any part of a constant is one
            return (_copy if isinstance(getattr(node, "slice", None), ast.Slice) else _part)(self.level(node.value))
        return self._call(node) if isinstance(node, ast.Call) else UNKNOWN

    def _joined(self, pieces: list[str | ast.expr]) -> int:
        """A string put together from text and values, in order."""
        text, found = "", 0
        for piece in pieces:
            if isinstance(piece, str):
                text += piece
                continue
            if text.endswith("-"):  # a negative number would make it `--`, which starts a comment
                return UNKNOWN
            value, plain, level = piece, True, None
            if isinstance(piece, ast.FormattedValue):
                value, plain = piece.value, piece.format_spec is None and piece.conversion in (-1, ord("s"))
                if piece.format_spec is not None:
                    if _NUMBER_SPEC.fullmatch(_text(piece.format_spec)):
                        level = 0
                    elif self.level(piece.format_spec) & (UNKNOWN | QUOTED):
                        return UNKNOWN
            quote = _doubled(value) if plain and self.doubling else ""
            if quote and text.endswith(quote) and _OPENS.search(text) and not _open(text[:-1]):
                level = QUOTED
            elif level is None:
                level = self.level(value)
                if level & QUOTED and not (plain and _OPENS.search(text + "'") and not _open(text)):
                    return UNKNOWN
                if isinstance(piece, ast.FormattedValue) and level & LIST:
                    level = _part(level)
            found |= level
            text += "0"
        found = _together([found])
        return (UNKNOWN if _open(text) else found) if found & QUOTED else found | _marks(text)

    def _call(self, call: ast.Call) -> int:
        given = [*call.args, *(keyword.value for keyword in call.keywords)]
        if isinstance(call.func, ast.Attribute):
            method = call.func.attr
            if method == "join" and len(given) == 1 and isinstance(given[0], (ast.GeneratorExp, ast.ListComp)):
                one = _pieces(given[0].elt)
                return self._joined([*one, *_pieces(call.func.value), *one])
            if method == "get" and given and not isinstance(given[0], ast.Starred):
                del given[0]  # a lookup in a constant gives a constant, whatever is looked up: `ORDERS.get(order, "id")`
            if "-{" in _text(call):  # as in `_joined`
                return UNKNOWN
            found = self._all([call.func.value, *given])
            return LIST | _copy(found)
        name = _callee(call)
        if self._builtin(call.func):
            if name in _NUMBERS or name in ("min", "max") and not call.keywords and any(map(_is_number, call.args)):
                return 0  # a string can't be compared with a number
            if name in _PICKS:
                return (_part if name in ("str", "repr") else _copy)(self._all(given))
            if name in _LISTS:
                return LIST | _copy(self._all(call.args)) | _held(self._all(keyword.value for keyword in call.keywords))
        return self._all(self._returned(call.func))

    def _builtin(self, func: ast.expr) -> bool:
        return isinstance(func, ast.Name) and self._lookup(func)[0] is None

    def _returned(self, func: ast.expr) -> list[ast.AST | None]:
        """What the function of this file that a name calls can return. Only None when that isn't what the call gives."""
        scope, bound = self._lookup(func) if isinstance(func, ast.Name) else (None, [])
        if self._loose(scope, _id(func)) or len(bound) != 1:
            return [None]
        function = bound[0][1]
        if function not in self._returns:
            inside = list(ast.walk(function))
            found = [node.value for node in inside if isinstance(node, ast.Return)]
            plain = isinstance(function, ast.FunctionDef) and not function.decorator_list and len(found) <= MAX_FOLLOWED
            self._returns[function] = found if plain and not any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in inside) else [None]
        return self._returns[function]

    # ── names ────────────────────────────────────────────────────────────

    def _loose(self, scope: ast.AST | None, name: str) -> bool:
        """Whether a name can change where `bound` doesn't say so, or isn't bound in this file."""
        return scope is None or name in self.rebound

    def _name(self, name: ast.Name) -> int:
        scope, bound = self._lookup(name)
        if self._loose(scope, name.id):
            return UNKNOWN
        key = (scope, name.id)
        if key not in self._named:
            self._named[key] = UNKNOWN
            found = _together(self._binding(scope, kind, value) for kind, value in bound)
            self._named[key] = found | self._added(scope, name.id) if found & LIST and not found & UNKNOWN else found
        return self._named[key]

    def _binding(self, scope: ast.AST, kind: str, value: ast.AST) -> int:
        if kind == "value":
            found = self.level(value.value)
            return _copy(found) if isinstance(value, ast.AugAssign) else found
        if kind == "items":
            return _part(self.level(value))
        if kind == "part":
            return self._unpacked(value)
        return self._param(scope, value) if kind == "param" else UNKNOWN

    def _unpacked(self, part: _Part) -> int:
        """One place of a tuple, or of the tuples that a function of this file returns."""
        whole = self._returned(part.of.func) if isinstance(part.of, ast.Call) else [part.of]
        if all(isinstance(node, ast.Tuple) and part.at < len(node.elts) and not any(isinstance(e, ast.Starred) for e in node.elts) for node in whole):
            return self._all(node.elts[part.at] for node in whole)
        return _part(self.level(part.of))

    def _added(self, scope: ast.AST, name: str) -> int:
        """What's added to the list, set or dict this name holds. One that goes where it can't be followed isn't fixed."""
        found = 0
        for use in self._uses(scope, name):
            node, parent = use, self.parents[use]
            while isinstance(parent, ast.BoolOp):
                node, parent = parent, self.parents[parent]
            outer = self.parents.get(parent)
            if isinstance(use.ctx, ast.Store) or isinstance(parent, (ast.FormattedValue, ast.Compare, ast.UnaryOp, ast.BinOp, ast.Starred,
                                                                     ast.If, ast.While, ast.For, ast.comprehension)):
                continue
            if isinstance(parent, ast.IfExp) and node is parent.test or isinstance(parent, ast.Subscript) and isinstance(parent.ctx, ast.Load):
                continue
            if isinstance(parent, ast.Attribute) and isinstance(outer, ast.Call):
                at = _ADDERS.get(parent.attr)
                if at is not None and len(outer.args) == at + 1 and not outer.keywords:
                    found |= (_part if parent.attr == "extend" else _held)(self.level(outer.args[at]))
                    continue
                if parent.attr in _READS:
                    continue
            if isinstance(parent, ast.Call) and (_callee(parent) in _READERS and self._builtin(parent.func) or _callee(parent) == "join"):
                continue
            return UNKNOWN
        return found

    def _param(self, function: ast.AST, param: ast.AST) -> int:
        """A parameter is what its calls pass, when this file has them all: the function is inside another one, or its name
        starts with `_`, and it's only ever called."""
        outside, spec = self._scope(function), function.args
        if (not isinstance(function, _FUNCTIONS) or function.decorator_list or isinstance(outside, ast.ClassDef)
                or isinstance(outside, ast.Module) and not function.name.startswith("_") or param in (spec.vararg, spec.kwarg)):
            return UNKNOWN
        placed = [*spec.posonlyargs, *spec.args]
        defaults = dict(zip(reversed(placed), reversed(spec.defaults))) | dict(zip(spec.kwonlyargs, spec.kw_defaults))
        found = 0
        uses = self._uses(outside, function.name)
        for use in uses:
            call = self.parents[use]
            if not isinstance(call, ast.Call) or call.func is not use or any(isinstance(a, ast.Starred) for a in call.args) \
                    or any(keyword.arg is None for keyword in call.keywords):
                return UNKNOWN
            at = placed.index(param) if param in placed else len(call.args)
            named = [keyword.value for keyword in call.keywords if keyword.arg == param.arg]
            value = call.args[at] if at < len(call.args) else named[0] if named else None
            found |= self.level(value) if value else _held(self.level(defaults.get(param)))  # all calls share a default list
        return _together([found]) if uses else UNKNOWN

    def _inside(self, node: ast.AST, child: ast.AST) -> ast.AST:
        """The scope a node's child is in. A function's defaults and decorators are outside of it, and so is what a comprehension
        goes through first."""
        if isinstance(node, ast.comprehension) and child is node.iter and node is self.parents[node].generators[0]:
            return self.scopes[self.parents[node]]
        inside = isinstance(node, _SCOPES) and isinstance(child, ast.stmt) or isinstance(node, ast.Lambda) and child is node.body
        return node if inside or isinstance(node, _COMPREHENSIONS) else self.scopes[node]

    def _scope(self, node: ast.AST) -> ast.AST:
        """The function, class or module a node is in."""
        scope = self.scopes[node]
        while isinstance(scope, _COMPREHENSIONS):
            scope = self.scopes[scope]
        return scope

    def _lookup(self, name: ast.Name) -> tuple[ast.AST | None, list[tuple[str, ast.AST]]]:
        """The scope a name is bound in, and what binds it there. None: a builtin, or nothing in this file."""
        first = scope = self.scopes[name]
        while scope is not None:
            bound = self.bound.get(scope, {}).get(name.id)
            if bound and (scope is first or not isinstance(scope, ast.ClassDef)):  # functions in a class don't see its names
                return scope, bound
            scope = self.scopes.get(scope)
        return None, []

    def _uses(self, scope: ast.AST, name: str) -> list[ast.AST]:
        """Where a name is read or bound, in its scope and the ones inside that see it."""
        if name not in self._used:
            self._used[name] = {}
            for use in self.names.get(name, ()):
                self._used[name].setdefault(self._lookup(use)[0], []).append(use)
        return self._used[name].get(scope, [])

    def _bind(self, node: ast.AST) -> None:
        pairs: list[tuple[str, str, ast.AST]] = []
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            alone = len(targets) == 1 and not isinstance(node, ast.NamedExpr)
            for target in targets:
                if isinstance(target, ast.Name):
                    pairs.append((target.id, "value" if alone else "unknown", node))
                elif isinstance(target, (ast.Tuple, ast.List)):
                    if alone and all(isinstance(part, ast.Name) for part in target.elts):  # `where, params = _filters(query)`
                        pairs += [(part.id, "part", _Part(node.value, at)) for at, part in enumerate(target.elts)]
                    else:
                        pairs += self._each(target, node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            pairs = self._each(node.target, node.iter)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            pairs = [(name.id, "unknown", node) for item in node.items if item.optional_vars for name in _names(item.optional_vars)]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            pairs = [((alias.asname or alias.name).split(".")[0], "unknown", node) for alias in node.names]
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
            pairs = [(node.rest if isinstance(node, ast.MatchMapping) else node.name, "unknown", node)]
        elif isinstance(node, ast.Delete):
            pairs = [(name.id, "unknown", node) for target in node.targets for name in _names(target)]
        elif isinstance(node, ast.arg):
            pairs = [(node.arg, "param", node)]
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            self.rebound.update(node.names)
        elif isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            pairs = [(node.name, "unknown" if isinstance(node, ast.ClassDef) else "def", node)]
        if pairs:
            above = self.parents[node]
            scope = above if isinstance(node, ast.comprehension) else self.parents[above] if isinstance(node, ast.arg) else self._scope(node)
            if isinstance(scope, ast.ClassDef):
                self.assigned.update(name for name, kind, _ in pairs if kind != "def")
            for name, kind, value in pairs:
                self.bound.setdefault(scope, {}).setdefault(name, []).append((kind, value))

    @staticmethod
    def _each(target: ast.expr, value: ast.expr) -> list[tuple[str, str, ast.AST]]:
        """The names that each get a part of a value. A `*rest` among them gets a list of its own."""
        kind = "unknown" if any(isinstance(node, ast.Starred) for node in ast.walk(target)) else "items"
        return [(name.id, kind, value) for name in _names(target)]


def _together(levels: Iterable[int]) -> int:
    """What values can hold side by side. Next to someone else's quote, a quoted one may be outside of its own."""
    found = 0
    for level in levels:
        found |= level
    return UNKNOWN if found & QUOTED and found & (LIST | MARKS) else found


def _copy(level: int) -> int:
    """For what takes a value apart: a quoted one can lose a quote in it."""
    return UNKNOWN if level & QUOTED else level


def _part(level: int) -> int:
    """One of the values in a list, or the list written out."""
    return _copy(level) & ~LIST


def _held(level: int) -> int:
    """For what goes into a list. A list in a list could get more by another name, and a quoted value printed in one is quoted again."""
    return UNKNOWN if level & (LIST | QUOTED) else level


def _marks(text: str) -> int:
    return MARKS if re.search(r"""['"`]""", text) or _HIDES.search(text) else 0


def _id(node: ast.AST) -> str:
    return getattr(node, "id", "") or getattr(node, "attr", "")


def _callee(call: ast.Call) -> str:
    return _id(call.func)


def _pieces(node: ast.AST) -> list[str | ast.expr]:
    if isinstance(node, ast.JoinedStr):
        return [piece for value in node.values for piece in _pieces(value)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _pieces(node.left) + _pieces(node.right)
    if isinstance(node, ast.Call) and _callee(node) == "format" and isinstance(getattr(node.func, "value", None), ast.Constant):
        texts = _text(node).split("{}")  # `'"{}"'.format(name)`, with nothing else in the braces
        if not re.search("[{}]", "".join(texts)) and not any(isinstance(arg, ast.Starred) for arg in node.args):
            return [texts[0], *(piece for arg, text in zip(node.args, texts[1:]) for piece in (ast.FormattedValue(arg, -1, None), text))]
    value = node.value if isinstance(node, ast.Constant) else None
    return [value.decode("latin-1") if isinstance(value, bytes) else value] if isinstance(value, (str, bytes)) else [node]


def _text(node: ast.AST) -> str:
    """The text a string is put together with, `{}` for each value."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _text(node.left)
    if isinstance(node, ast.Call):
        return _text(node.func.value) if isinstance(node.func, ast.Attribute) and node.func.attr == "format" else ""
    return "".join(piece if isinstance(piece, str) else "{}" for piece in _pieces(node))


def _only_numbers(node: ast.AST) -> bool:
    """`"LIMIT %d OFFSET %d"`, whose values have to be numbers."""
    return (isinstance(node, ast.Constant) and isinstance(node.value, str) and "-%" not in node.value
            and all(c in "dioxXeEfFgG%" for c in _CONVERSION.findall(node.value)))


def _is_number(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, (int, float))


def _doubled(node: ast.AST) -> str:
    """The quote that `x.replace("'", "''")` doubles, or the one around a name, `"`."""
    if not isinstance(node, ast.Call) or _callee(node) != "replace" or node.keywords:
        return ""
    given = [getattr(arg, "value", None) for arg in node.args]
    return next((quote for quote in "'\"" if given == [quote, quote * 2]), "")


def _open(text: str) -> bool:
    """Whether the text can end inside quotes, where a quoted value's own quotes would close them, or in what hides them."""
    return any(text.count(quote) % 2 for quote in "'\"`") or _HIDES.search(text) is not None


def _names(target: ast.AST) -> list[ast.Name]:
    return [node for node in ast.walk(target) if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load)]
