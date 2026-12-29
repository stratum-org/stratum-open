"""A coroutine called without `await` in Python.

`f()` inside an `async def`, where `f` is a coroutine, makes a coroutine
object and runs nothing: no error, just a "never awaited" warning if anyone is
looking. Without types we can't know `f` is a coroutine, but the file says so
when the same call is awaited elsewhere in it, or when the PR's removed lines
awaited it. So a call is flagged when:

- it's on an added line inside an `async def` (not inside a nested `def` or
  `lambda`),
- the same callee (`self._fin.close`, `ensure_awaitable`) is awaited
  somewhere in the file, or on a line the PR removed (`await store(x).get(y)`
  awaits what `get` gives, and says nothing about `store`),
- and its value isn't awaited, passed to another call (`create_task(f())`,
  `gather(f())`), entered by `async with`, looped over by `async for` (unless
  the file or a removed line loops over `await f()`), yielded, or put in a name
  that is awaited later, handed to an awaited call (`await wait_for(coro, 5)`)
  or made a task of (`create_task(coro)`).

`f() if x else g()`, `x or f()` and `x and f()` are awaited when the whole is.
A call in a list is most likely for `gather`; one in a dict or set
comprehension, or in a conditional in a collection, is flagged unless the
function runs all that the collection holds. `asyncio.create_task(f())` on its
own is fine, since `f` then runs without an `await`, and so is `f()` where an
`if iscoroutinefunction(f)` says that `f` isn't one. A chain such as
`store(x).get(y)` that only a removed line awaited is fine only where it's sure
to be run.

With the file's full text the code is parsed; without it only single lines are
read, so less is caught.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from bisect import bisect_left
from collections.abc import Iterator
from functools import partial
from itertools import accumulate, islice, pairwise

from stratum_open.checks.common import extension
from stratum_open.diff import FileDiff, Hunk
from stratum_open.findings import Finding

RULE = "code/missing-await"
_AWAITED = re.compile(r"\bawait\s+([A-Za-z_][\w.]*)\s*\(")
_AWAITED_LOOP = re.compile(r"^[ \t]*async\s+for\s.*\sin[\s(]+await\s+([A-Za-z_][\w.]*)\s*\(", re.MULTILINE)
_ASYNC_DEF = re.compile(r"^\s*async\s+def\s")
_ASKS = re.compile(r"is_?(?:coroutine_?function|async_?(?:function|callable))$")  # `iscoroutinefunction`, `is_async_callable`
_STARTS = ("create_task", "ensure_future", "async_create_task")  # the last is Home Assistant's
# Those that are surely no coroutines themselves, as a to-do app's `repo.create_task(title)` can be.
_STARTED = rf"(?:\basyncio|loop(?:\(\))?|\btg|\bhass)\.(?:{'|'.join(_STARTS)})"
_STATEMENT = re.compile(r"\s*(?:return\s+|[\w.]+(?:\s*,\s*[\w.]+)*\s*=\s*)?([A-Za-z_][\w.]*)\s*\(")
_BUDGET = 500_000  # how many tokens are read per file to see where calls end: thousands that never do would take minutes
_LINE = 10_000  # how much of a line is read at a time: a longer one would be copied for each of thousands of calls in it
_LINKS = 30  # how far back the start of a chain of calls is looked for, so that a hostile one can't take minutes
_COLLECTIONS = (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def check(files: list[FileDiff], contents: dict[str, str] | None = None, failed: set[str] | None = None) -> list[Finding]:
    """`failed` gets the files whose full text there's none of, or can't be parsed."""
    findings: list[Finding] = []
    for file in files:
        if extension(file.path) != ".py" or file.status == "deleted":
            continue
        added = {number for number, _ in file.added()}
        if not added:
            continue
        text = (contents or {}).get(file.path)
        olds, budget = [io.StringIO(old) for old in _old_texts(file, text)], iter(range(_BUDGET))
        # The names each hunk's removed lines awaited.
        removed = [(hunk, _removed_awaits(hunk, old, budget)) for hunk, old in zip(file.hunks, olds)]
        tree = _parse(text) if text is not None else None
        if tree is not None:
            # The names an `async for` loops over as `await f()`, in the file or in a hunk's old lines.
            loops = {name for node in ast.walk(tree) if isinstance(node, ast.AsyncFor) or getattr(node, "is_async", 0) for name in _awaits(node.iter)}
            for old in olds:
                loops.update(_awaited_call(old, m, budget) for m in _AWAITED_LOOP.finditer(old.getvalue()))
            # The removed names each with a new-file line from their hunk, to place them in a class.
            hits = _from_tree(tree, added, [(at, name) for hunk, names in removed for at in [_anchor(hunk)] for name in names], loops)
        else:
            hits = _from_lines(removed, added, budget)
            if failed is not None and touches_async(file):
                failed.add(file.path)
        findings.extend(_finding(file.path, number, name) for number, name in sorted(set(hits)))
    return findings


def touches_async(file: FileDiff) -> bool:
    """Whether a Python file's change is in or near async code, so its full
    text is worth fetching for this check."""
    return any("async def" in hunk.header for hunk in file.hunks) or any(
        "await" in line.text or "async " in line.text for hunk in file.hunks for line in hunk.lines
    )


def _parse(text: str) -> ast.Module | None:
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):  # the last two: a huge generated expression
        return None


def _name(node: ast.AST, links: int = 0) -> str | None:
    """`a.b.c` for a Name/Attribute chain, else None. With `links`, `a().b[].c` for one with calls and items in it, up to that many parts back."""
    parts = []
    while isinstance(node, ast.Attribute) or len(parts) < links and isinstance(node, (ast.Call, ast.Subscript)):
        parts.append(f".{node.attr}" if isinstance(node, ast.Attribute) else "()" if isinstance(node, ast.Call) else "[]")
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id + "".join(reversed(parts)) if isinstance(node, ast.Name) else None


def _awaits(node: ast.AST) -> set[str]:
    return {name for n in ast.walk(node) if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)
            for name in [_name(n.value.func)] if name}


def _old_texts(file: FileDiff, text: str | None) -> Iterator[str]:
    """Each hunk's old lines. With the file's text at hand, the lines from there to the next hunk too: a call can end below its hunk."""
    lines = text.split("\n") if text is not None else []
    ends = [hunk.new_start - 1 for hunk in file.hunks[1:]]
    for hunk, end in zip(file.hunks, [*ends, None]):
        start = max([hunk.new_start, *(line.new for line in hunk.lines if line.new)])
        yield "\n".join([line.text for line in hunk.lines if line.kind != "+"] + lines[start:end])


def _removed_awaits(hunk: Hunk, old: io.StringIO, budget: Iterator[int]) -> set[str]:
    """The names a hunk's removed lines await a call of. `old`: its text from `_old_texts`."""
    names, start = set(), 0
    for line in hunk.lines:
        if line.kind == "-":
            names.update(_awaited_call(old, m, budget, start) for m in _AWAITED.finditer(line.text))
        if line.kind != "+":
            start += len(line.text) + 1
    return names - {""}


def _awaited_call(text: io.StringIO, match: re.Match, budget: Iterator[int], start: int = 0) -> str:
    """The name whose call is awaited: in `await store(x).get(y)` that's `store().get`, and `store()` is called without one."""
    whole = _expression(text, match, budget, start)
    return whole[:-2] if whole.endswith("()") else ""


def _expression(text: io.StringIO, match: re.Match, budget: Iterator[int], start: int = 0) -> str:
    """The expression that starts with a match's name and `(`, as `store().get()`. `start`: where the match's line does.
    When the text stops before the expression does, or the budget, it's what there is: that may be all."""
    text.seek(start + match.end() - 1)
    tokens = islice(tokenize.generate_tokens(partial(text.readline, _LINE)), 1, None)  # from after its `(`
    whole, depth, below = f"{match[1]}()", 1, False
    try:
        for _, token in zip(budget, tokens):
            sign = token.string if token.type == tokenize.OP else ""
            if depth:
                depth += (sign in ("(", "[", "{")) - (sign in (")", "]", "}"))
            elif token.type in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
                below = True
            elif sign in ("(", "[") and not below:  # on a line below, it's that line's own
                whole, depth = whole + ("()" if sign == "(" else "[]"), 1
            elif sign == "." or whole.endswith("."):
                whole, below = whole + token.string, False
            else:
                return whole
    except (tokenize.TokenError, SyntaxError, ValueError):  # the text stops too soon, or isn't Python
        pass
    return whole


def _anchor(hunk) -> int:
    """A new-file line in the hunk, near its removed lines."""
    return next((line.new for line in hunk.lines if line.new is not None), hunk.new_start)


def _own(name: str) -> bool:
    return name.startswith(("self.", "cls."))


def _from_tree(tree: ast.Module, added: set[int], removed: list[tuple[int, str]], loops: set[str]) -> list[tuple[int, str]]:
    """`self.x.y` means something different in each class (one class's
    `self._file` can be a sync file, another's an async one), so those names
    count as awaited only within their class, and a removed one only in the
    class its hunk is in; other names, file-wide."""
    module_wide = {n for n in _awaits(tree) if not _own(n)} | {n for _, n in removed if not _own(n)}
    hits = []
    scopes: list[tuple[ast.AST, set[str]]] = [(tree, set())]
    while scopes:
        scope, own = scopes.pop()
        for node in ast.iter_child_nodes(scope):
            if isinstance(node, ast.ClassDef):
                span = range(node.lineno, (node.end_lineno or node.lineno) + 1)
                mine = {n for n in _awaits(node) if _own(n)} | {n for at, n in removed if _own(n) and at in span}
                scopes.append((node, mine))
            elif isinstance(node, ast.AsyncFunctionDef):
                hits.extend(_in_async(node, added, module_wide | own, loops))
                scopes.append((node, own))
            elif isinstance(node, (ast.FunctionDef, ast.If, ast.Try, ast.TryStar, ast.ExceptHandler, ast.With, ast.AsyncWith,
                                   ast.For, ast.AsyncFor, ast.While, ast.Match, ast.match_case)):
                scopes.append((node, own))
    return hits


def _run_by(node: ast.AST) -> list[ast.expr]:
    """What a call runs of what it's given: `create_task(coro)`, whatever that's called on, `asyncio.gather(a, b)`, `await asyncio.wait_for(coro, 5)`."""
    call = node.value if isinstance(node, ast.Await) else node
    if not isinstance(call, ast.Call):
        return []
    name = (_name(call.func) or f".{getattr(call.func, 'attr', '')}").removeprefix("asyncio.")
    if name == "gather":
        return call.args
    if name.rpartition(".")[2] in _STARTS or name == "shield" or name == "wait_for" and call is not node:  # not a task's `name=`, or the timeout
        return call.args[:1] or [k.value for k in call.keywords if k.arg in ("coro", "coro_or_future")]
    return []


def _plain_when(test: ast.expr, holds: bool) -> set[str]:
    """The names a condition says aren't coroutine functions, when it holds or when it doesn't."""
    while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        test, holds = test.operand, not holds
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) == holds:
        return {name for value in test.values for name in _plain_when(value, holds)}
    asks = isinstance(test, ast.Call) and test.args and not holds and _ASKS.search(_name(test.func) or "")
    return {_name(test.args[0]) or ""} if asks else set()


def _plain_calls(nodes: list[ast.AST], calls: list[ast.Call]) -> set[ast.AST]:
    """The calls of `f`, of those given, where it isn't a coroutine function: on that side of an `if iscoroutinefunction(f)`, or right after one that returns."""
    sides: list[tuple[set[str], list[ast.AST]]] = []
    for node in nodes:
        if isinstance(node, (ast.If, ast.IfExp)):
            sides += [(_plain_when(node.test, holds), side if isinstance(side, list) else [side]) for holds, side in ((True, node.body), (False, node.orelse))]
        for block in (getattr(node, "body", None), getattr(node, "orelse", None), getattr(node, "finalbody", None)):
            if isinstance(block, list):
                sides += [(_plain_when(first.test, False), [then]) for first, then in pairwise(block)
                          if isinstance(first, ast.If) and isinstance(first.body[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break))]
    called: dict[str | None, list[ast.AST]] = {}
    stored: dict[str | None, list[ast.AST]] = {}
    for node in sorted(calls, key=_at):
        called.setdefault(_name(node.func), []).append(node)
    for node in sorted((n for n in nodes if isinstance(getattr(n, "ctx", None), ast.Store)), key=_at):
        stored.setdefault(_name(node), []).append(node)
    return {call for names, side in sides if side for name in names & called.keys()  # not after `f = to_async(f)`, or `h = other` for `h.run`
            if not any(_inside(side, stored.get(part, [])) for part in accumulate(name.split("."), "{}.{}".format)) for call in _inside(side, called[name])}


def _at(node: ast.AST) -> tuple[int, int]:
    return node.lineno, node.col_offset


def _inside(side: list[ast.AST], nodes: list[ast.AST]) -> list[ast.AST]:
    """Those of some nodes, given in order, that are in one side of an `if`. Walking each side of a long `elif` chain would take minutes."""
    return nodes[bisect_left(nodes, _at(side[0]), key=_at):bisect_left(nodes, (side[-1].end_lineno, side[-1].end_col_offset), key=_at)]


def _in_async(func: ast.AsyncFunctionDef, added: set[int], awaited: set[str], loops: set[str]) -> list[tuple[int, str]]:
    """Unawaited calls in one async function's own body. `loops`: the names whose awaited call an `async for` loops over."""
    parents: dict[ast.AST, ast.AST] = {}
    stack: list[ast.AST] = list(func.body)
    for child in func.body:
        parents[child] = func
    calls = []
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue  # its own scope: a nested sync def can't await, a nested async def is walked on its own
        if isinstance(node, ast.Call):
            calls.append(node)
        for child in ast.iter_child_nodes(node):
            parents[child] = node
            stack.append(child)
    nodes = list(ast.walk(func))
    given = [n for n in nodes if isinstance(n, ast.Call) and n.args]
    run = {arg for n in nodes for arg in _run_by(n)}
    run_names = {n.value.id for n in nodes if isinstance(n, ast.Await) and isinstance(n.value, ast.Name)}
    run_names |= {arg.id for arg in run if isinstance(arg, ast.Name)}
    # The collections that all of is run: `gather(*jobs)`, `asyncio.as_completed(jobs)`, `for job in jobs.values(): await job`.
    whole = {arg.value for arg in run if isinstance(arg, ast.Starred)}
    whole |= {n.args[0] for n in given if _name(n.func) == "asyncio.as_completed"}
    whole |= {n.iter for n in nodes if isinstance(n, (ast.For, ast.comprehension)) and any(getattr(t, "id", None) in run_names for t in ast.walk(n.target))}
    # `jobs[]` is what's in a dict: `gather(*jobs.values())` runs that, `gather(*jobs)` takes its keys.
    whole_names = {f"{_name(n.func.value)}[]" if isinstance(n, ast.Call) and getattr(n.func, "attr", "") in ("values", "items")
                   else _name(n) for n in whole} - {None, "None[]"}
    run_names |= {name for name in whole_names if name.endswith("[]")}  # `jobs[n] = f(n)`
    run_names |= {n.args[0].id for n in given if isinstance(n.args[0], ast.Name) and getattr(n.func, "attr", "") in ("append", "add")
                  and _name(n.func.value) in whole_names}
    # A name handed to an awaited call is taken to be awaited by it: `await with_retries(coro)`.
    awaited_names = run_names | {arg.id for n in nodes if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)
                                 for arg in n.value.args + [k.value for k in n.value.keywords] if isinstance(arg, ast.Name)}
    hits: list[ast.Call] = []
    for call in calls:
        name = _name(call.func, _LINKS)
        if name not in awaited or call.lineno not in added:
            continue
        chained = ")" in name  # `store(x).get(y)`, which only a removed line awaited: what it's handed to has to run it for sure
        node, parent, held = call, parents.get(call), None
        while (isinstance(parent, ast.IfExp) and node is not parent.test  # as a condition, a coroutine is always true
               or isinstance(parent, ast.BoolOp) and node is parent.values[-1]
               or not held and isinstance(parent, _COLLECTIONS) and node is not getattr(parent, "key", None)):
            held = held or isinstance(parent, _COLLECTIONS) and parent
            node, parent = parent, parents.get(parent)
        by_key = isinstance(held, (ast.Dict, ast.DictComp))
        if node in whole and not by_key if held else isinstance(parent, ast.Await) or node in run:
            continue
        if isinstance(parent, (ast.Assign, ast.AnnAssign)):
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            names = whole_names if held else awaited_names if node is call and not chained else run_names
            if any((f"{_name(t)}[]" if by_key else _name(t, 0 if held else 1)) in names for t in targets):
                continue  # `fut = f()` ... `await fut`
        if chained:
            hits.append(call)
            continue
        parent = parents.get(call)
        if isinstance(parent, (ast.Call, ast.keyword, ast.Yield, ast.YieldFrom, ast.Starred)):
            continue  # handed to something that takes a coroutine
        if isinstance(parent, ast.Expr) and re.search(f"{_STARTED}$", name):
            continue
        if isinstance(parent, ast.withitem) and isinstance(parents.get(parent), ast.AsyncWith):
            continue  # `async with pool.acquire() as conn:` awaits the context manager's __aenter__
        if isinstance(parent, ast.AsyncFor) and call is parent.iter and name not in loops:
            continue  # `async for item in f():` steps through an async generator, which can't be awaited
        if isinstance(parent, (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.comprehension, ast.ListComp, ast.GeneratorExp)):
            continue  # collected, most likely for gather()
        hits.append(call)
    plain = _plain_calls(nodes, hits) if hits else set()
    return [(call.lineno, _name(call.func, _LINKS)) for call in hits if call not in plain]


def _from_lines(removed: list[tuple[Hunk, set[str]]], added: set[int], budget: Iterator[int]) -> list[tuple[int, str]]:
    """No full text, so only the plainest case: in a hunk that shows it's
    inside an `async def`, an added line whose whole statement is a call
    (`f(...)`, `x = f(...)`, `return f(...)`) that a removed line of the
    same hunk awaited. A call nested in another (`create_task(f())`) or in a
    collection can't be told apart from one handed on, so it's left alone."""
    hits = []
    for hunk, awaited in removed:
        if not awaited:
            continue
        in_async, at = "async def" in hunk.header, 0
        starts = {name.split("(")[0] for name in awaited}
        text = io.StringIO("\n".join(line.text for line in hunk.lines if line.kind != "-"))
        for line in hunk.lines:
            if line.kind == "-":
                continue
            if _ASYNC_DEF.match(line.text):
                in_async = True
            call = _STATEMENT.match(line.text) if line.new in added and in_async and "await" not in line.text else None
            whole = _expression(text, call, budget, at) if call and call[1] in starts else ""
            name = next((name for name in accumulate(whole.split("()")[:-1][:_LINKS], "{}(){}".format) if name in awaited), None)
            if name:
                hits.append((line.new, name))
            at += len(line.text) + 1
    return hits


SYNC_FILE_RULE = "code/await-sync-file"
_FILE_METHODS = {"read", "readline", "readlines", "write", "writelines", "close", "flush", "seek", "tell", "truncate"}


def check_sync_files(files: list[FileDiff], contents: dict[str, str] | None = None, failed: set[str] | None = None) -> list[Finding]:
    """The opposite mistake: `await` on a method of a plain file from the
    builtin `open()`. Its `read()` returns bytes and `close()` None, so the
    `await` raises TypeError. Needs the full text, and stays quiet in a file
    that defines or imports its own `open` (aiofiles, anyio). `failed`: as in
    `check`."""
    findings: list[Finding] = []
    for file in files:
        if extension(file.path) != ".py" or file.status == "deleted":
            continue
        added = {number for number, _ in file.added()}
        text = (contents or {}).get(file.path)
        tree = _parse(text) if added and text is not None else None
        if tree is None and added and failed is not None and touches_async(file):
            failed.add(file.path)
        if tree is None or _shadows_open(tree):
            continue
        # A class's `self.` files are matched against its methods' awaits; a
        # function's local files against its own body's. Nothing crosses over.
        for scope in ast.walk(tree):
            if isinstance(scope, ast.ClassDef):
                plain, body = _plain_files(scope, own=True), list(ast.walk(scope))
            elif isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                plain, body = _plain_files(scope, own=False), _own_body(scope)
            else:
                continue
            for node in body if plain else []:
                if (isinstance(node, ast.Await) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute)
                        and node.value.func.attr in _FILE_METHODS and _name(node.value.func.value) in plain and node.lineno in added):
                    findings.append(_sync_file_finding(file.path, node.lineno, f"{_name(node.value.func.value)}.{node.value.func.attr}"))
    unique = {(f.path, f.line_start): f for f in findings}
    return list(unique.values())


def _shadows_open(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)) and any((a.asname or a.name) == "open" for a in node.names):
            return True
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "open" for t in node.targets):
            return True
    return any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "open" for n in tree.body)


def _own_body(func: ast.AST) -> list[ast.AST]:
    """A function's nodes, without those of the functions and classes in it."""
    nodes, stack = [], list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        nodes.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return nodes


def _plain_files(scope: ast.AST, *, own: bool) -> set[str]:
    """What a scope binds only to the builtin `open()` (or resets to None):
    a class's `self.`/`cls.` attributes (`own`), or a function's local names.
    A name it also binds to anything else (`anyio.wrap_file(f)`, a parameter
    passed in) may be async by then, so it's left out."""
    def is_open(value: ast.AST | None) -> bool:
        return isinstance(value, ast.Call) and _name(value.func) in ("open", "io.open")

    def wanted(name: str | None) -> bool:
        return bool(name) and (name.startswith(("self.", "cls.")) if own else "." not in name)

    nodes = list(ast.walk(scope)) if own else _own_body(scope)
    opened, other = set(), set()
    for node in nodes:
        pairs: list[tuple[ast.AST, ast.AST | None]] = []
        if isinstance(node, ast.Assign):
            pairs = [(t, node.value) for t in node.targets]
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            pairs = [(node.target, node.value if isinstance(node, ast.AnnAssign) else None)]
        elif isinstance(node, (ast.With, ast.AsyncWith)):  # `async with` is someone else's open
            pairs = [(item.optional_vars, item.context_expr if isinstance(node, ast.With) else None)
                     for item in node.items if item.optional_vars is not None]
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            pairs = [(node.target, None)]
        for target, value in pairs:
            name = _name(target)
            if not wanted(name):
                continue
            if is_open(value):
                opened.add(name)
            elif not (isinstance(value, ast.Constant) and value.value is None):
                other.add(name)
    if not own and isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        other |= {a.arg for a in scope.args.args + scope.args.kwonlyargs + scope.args.posonlyargs}
    return opened - other


def _sync_file_finding(path: str, number: int, call: str) -> Finding:
    return Finding(
        title=f"`await {call}()` on a plain file",
        detail=(
            f"`{call.rsplit('.', 1)[0]}` comes from the builtin `open()`, whose methods aren't coroutines: "
            f"`{call}()` returns its result directly, so awaiting it raises TypeError."
        ),
        severity="high", category="bug", path=path, line_start=number, line_end=number,
        suggestion="Drop the `await`, or open the file with an async library (aiofiles, anyio) if it must not block.",
        source="check", rule=SYNC_FILE_RULE, confidence=0.9,
    )


def _finding(path: str, number: int, name: str) -> Finding:
    return Finding(
        title=f"`{name}()` isn't awaited",
        detail=(
            f"`{name}()` is awaited elsewhere in this file, so it's a coroutine (or returns an awaitable), "
            "but here inside an `async def` it's called without `await`. That only creates the coroutine: "
            "its code never runs, and the value used is a coroutine object rather than its result."
        ),
        severity="medium", category="bug", path=path, line_start=number, line_end=number,
        suggestion=f"Write `await {name}(...)`, or pass the coroutine to `asyncio.create_task` if it's meant to run in the background.",
        source="check", rule=RULE, confidence=0.8,
    )
