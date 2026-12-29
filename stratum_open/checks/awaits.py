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
own is fine, since `f` then runs without an `await`, and so is one that's kept as
a task, not as what `f` gives. So is `f()` where an
`if iscoroutinefunction(f)` says that `f` isn't one. Nor is there anything to
await when the PR has made `f` a plain `def` (see `_Functions`). A chain such
as `store(x).get(y)` that only a removed line awaited is fine only where it's
sure to be run.

With the file's full text the code is parsed; without it only single lines are
read, so less is caught.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
import warnings
from bisect import bisect_left
from collections.abc import Iterator
from functools import partial
from itertools import accumulate, islice, pairwise
from typing import NamedTuple

from stratum_open.checks.common import extension
from stratum_open.checks.sql_values import Values
from stratum_open.diff import FileDiff, Hunk
from stratum_open.findings import Finding

RULE = "code/missing-await"
_AWAITED = re.compile(r"\bawait\s+([A-Za-z_][\w.]*)\s*\(")
_AWAITED_LOOP = re.compile(r"^[ \t]*async\s+for\s.*\sin[\s(]+await\s+([A-Za-z_][\w.]*)\s*\(", re.MULTILINE)
_ASYNC_DEF = re.compile(r"^\s*async\s+def\s")
_DEF = re.compile(r"\s*(async\s+)?def\s+(\w+)")
_ASKS = re.compile(r"is_?(?:coroutine_?function|async_?(?:function|callable))$")  # `iscoroutinefunction`, `is_async_callable`
_ASYNC_FLAG = re.compile(r"(?:^|_)(?:(?P<waits>async|coro|coroutine|awaitable)|sync)$")  # `self._is_async`, `run_sync`
_STARTS = ("create_task", "ensure_future", "async_create_task")  # the last is Home Assistant's
# Those that are surely no coroutines themselves, as a to-do app's `repo.create_task(title)` can be.
_STARTED = rf"(?:\basyncio|loop(?:\(\))?|\btg|\bhass)\.(?:{'|'.join(_STARTS)})"
_OF_A_TASK = {"add_done_callback", "cancel", "cancelled", "done"}
_SAYS_TASK = re.compile(r"(?i)task|future")
_STATEMENT = re.compile(r"\s*(?:return\s+|[\w.]+(?:\s*,\s*[\w.]+)*\s*=\s*)?([A-Za-z_][\w.]*)\s*\(")
# A line, after the one it's in, that ends where what's to be run goes: `await asyncio.gather(`, or that and then `*(`.
_RUNS_NEXT = re.compile(rf"(?:(?<![\w.])(?:asyncio\.)?(?:gather|shield)|\bawait\s+(?:asyncio\.)?wait_for|{_STARTED})\(\s*(?:\*[(\[])?$")
_BUDGET = 500_000  # how many tokens are read per file to see where calls end: thousands that never do would take minutes
_LINE = 10_000  # how much of a line is read at a time: a longer one would be copied for each of thousands of calls in it
_LINKS = 30  # how far back the start of a chain of calls is looked for, so that a hostile one can't take minutes
_COLLECTIONS = (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def check(files: list[FileDiff], contents: dict[str, str] | None = None, failed: set[str] | None = None) -> list[Finding]:
    """`failed` gets the files whose full text there's none of, or can't be parsed."""
    findings: list[Finding] = []
    files = [file for file in files if extension(file.path) == ".py" and file.status != "deleted" and file.added()]
    trees = {file.path: tree for file in files if (text := (contents or {}).get(file.path)) is not None and (tree := _parse(text)) is not None}
    functions = _Functions(files, trees)
    for file in files:
        added = {number for number, _ in file.added()}
        text, tree = (contents or {}).get(file.path), trees.get(file.path)
        olds, budget = [io.StringIO(old) for old in _old_texts(file, text)], iter(range(_BUDGET))
        # The names each hunk's removed lines awaited.
        removed = [(hunk, _removed_awaits(hunk, old, budget)) for hunk, old in zip(file.hunks, olds)]
        if tree is not None:
            # The names an `async for` loops over as `await f()`, in the file or in a hunk's old lines.
            loops = {name for node in ast.walk(tree) if isinstance(node, ast.AsyncFor) or getattr(node, "is_async", 0) for name in _awaits(node.iter)}
            for old in olds:
                loops.update(_awaited_call(old, m, budget) for m in _AWAITED_LOOP.finditer(old.getvalue()))
            # The removed names each with a new-file line from their hunk, to place them in a class.
            calls = _from_tree(tree, added, [(at, name) for hunk, names in removed for at in [_anchor(hunk)] for name in names], loops)
            hits = [(call.lineno, _name(call.func, _LINKS)) for call in calls if not functions.settled(file.path, call)]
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
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # an invalid escape like "\d" is a SyntaxWarning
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
    whole, _ = _expression(text, match, budget, start)
    return whole[:-2] if whole.endswith("()") else ""


def _expression(text: io.StringIO, match: re.Match, budget: Iterator[int], start: int = 0) -> tuple[str, str]:
    """The expression that starts with a match's name and `(`, as `store().get()`, and what comes after it. `start`: where the
    match's line does. When the text stops before the expression does, or the budget, it's what there is: that may be all."""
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
                return whole, token.string
    except (tokenize.TokenError, SyntaxError, ValueError):  # the text stops too soon, or isn't Python
        pass
    return whole, ""


def _anchor(hunk) -> int:
    """A new-file line in the hunk, near its removed lines."""
    return next((line.new for line in hunk.lines if line.new is not None), hunk.new_start)


def _own(name: str) -> bool:
    return name.startswith(("self.", "cls."))


def _self(name: str | None) -> str:
    """A name with `self.` for `cls.`: a method is one thing by both."""
    return f"self.{name[4:]}" if name and name.startswith("cls.") else name or ""


def _targets(node: ast.Assign | ast.AnnAssign | ast.AugAssign | ast.For) -> list[ast.expr]:
    return node.targets if isinstance(node, ast.Assign) else [node.target]


def _from_tree(tree: ast.Module, added: set[int], removed: list[tuple[int, str]], loops: set[str]) -> list[ast.Call]:
    """`self.x.y` means something different in each class (one class's
    `self._file` can be a sync file, another's an async one), so those names
    count as awaited only within their class, and a removed one only in the
    class its hunk is in. A function's parameter or variable `f` is its own too,
    so `f()` counts only within it; other names, file-wide."""
    module_wide = {n for n in _awaits(tree) if not _own(n)} | {n for _, n in removed if not _own(n)}
    hits = []
    scopes: list[tuple[ast.AST, set[str], set[str]]] = [(tree, set(), set())]
    while scopes:
        scope, own, plain = scopes.pop()
        for node in ast.iter_child_nodes(scope):
            inside = plain  # the parameters and variables here that aren't awaited where they can be
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                mine = {n.arg if isinstance(n, ast.arg) else n.id for n in _own_body(node)
                        if isinstance(n, ast.arg) or isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
                inside = plain - mine | mine - _awaits(node) - {name for _, name in removed}
            if isinstance(node, ast.ClassDef):
                span = range(node.lineno, (node.end_lineno or node.lineno) + 1)
                mine = {n for n in _awaits(node) if _own(n)} | {n for at, n in removed if _own(n) and at in span}
                scopes.append((node, mine, inside))
            elif isinstance(node, ast.AsyncFunctionDef):
                hits.extend(_in_async(node, added, (module_wide | own) - inside, loops))
                scopes.append((node, own, inside))
            elif isinstance(node, (ast.FunctionDef, ast.If, ast.Try, ast.TryStar, ast.ExceptHandler, ast.With, ast.AsyncWith,
                                   ast.For, ast.AsyncFor, ast.While, ast.Match, ast.match_case)):
                scopes.append((node, own, inside))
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
    """The names a condition says aren't coroutine functions, when it holds or when it doesn't. `*` is for any that it can be
    about: all of them for a flag such as `is_async`, and `client.*` for `isinstance(client, AsyncClient)`."""
    while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        test, holds = test.operand, not holds
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) == holds:
        return {name for value in test.values for name in _plain_when(value, holds)}
    if flag := _ASYNC_FLAG.search((_name(test) or "").rpartition(".")[2].strip("_")):
        return {"*"} if bool(flag["waits"]) != holds else set()
    if holds or not isinstance(test, ast.Call) or not test.args:
        return set()
    asked, asks = _name(test.args[0]) or "", _name(test.func) or ""
    if asks == "isinstance" and (_name(test.args[-1]) or "").rpartition(".")[2].startswith("Async"):
        return {f"{asked}.*"}
    return {asked} if _ASKS.search(asks) else set()


def _plain_beside(test: ast.expr, holds: bool, other: list[ast.AST]) -> set[str]:
    """`_plain_when`, with the names that are awaited on the condition's `other` side for a `*`. Not when that's an `elif`: a
    long chain of them would be read again for each."""
    names = _plain_when(test, holds)
    starts = tuple(name[:-1] for name in names if name.endswith("*"))
    if starts and not (len(other) == 1 and isinstance(other[0], (ast.If, ast.IfExp))):
        names |= {name for node in other for name in _awaits(node) if name.startswith(starts)}
    return names


def _plain_calls(nodes: list[ast.AST], calls: list[ast.Call]) -> set[ast.AST]:
    """The calls of `f`, of those given, where it isn't a coroutine function: on that side of an `if iscoroutinefunction(f)`, or right after one that returns."""
    sides: list[tuple[set[str], list[ast.AST]]] = []
    for node in nodes:
        if isinstance(node, (ast.If, ast.IfExp)):
            body, orelse = (side if isinstance(side, list) else [side] for side in (node.body, node.orelse))
            sides += [(_plain_beside(node.test, True, orelse), body), (_plain_beside(node.test, False, body), orelse)]
        for block in (getattr(node, "body", None), getattr(node, "orelse", None), getattr(node, "finalbody", None)):
            if isinstance(block, list):
                sides += [side for first, then in pairwise(block)
                          if isinstance(first, ast.If) and isinstance(first.body[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break))
                          for side in ((_plain_beside(first.test, False, first.body), [then]), (_plain_beside(first.test, True, [then]), first.body))]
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


def _in_async(func: ast.AsyncFunctionDef, added: set[int], awaited: set[str], loops: set[str]) -> list[ast.Call]:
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
    # The names of what's used as a task, not as what it gives: `job.cancel()`, `asyncio.wait({job})`, `tasks.add(job)`, `tasks[job]`.
    waited = {n.args[0] for n in given if _name(n.func) == "asyncio.wait"}
    tasks = {part.id for arg in waited for part in (arg, *getattr(arg, "elts", ())) if isinstance(part, ast.Name)}
    tasks |= {n.func.value.id for n in nodes if isinstance(n, ast.Call) and getattr(n.func, "attr", "") in _OF_A_TASK and isinstance(n.func.value, ast.Name)}
    kept = [(n.func.value, n.args[0]) for n in given if getattr(n.func, "attr", "") in ("add", "append")]
    kept += [(n.value, n.slice) for n in nodes if isinstance(n, ast.Subscript)]
    tasks |= {part.id for where, part in kept if isinstance(part, ast.Name) and _SAYS_TASK.search(f"{_name(where)} {part.id}")}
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
            names = whole_names if held else awaited_names if node is call and not chained else run_names
            if any((f"{_name(t)}[]" if by_key else _name(t, 0 if held else 1)) in names for t in _targets(parent)):
                continue  # `fut = f()` ... `await fut`
        if chained:
            hits.append(call)
            continue
        parent = parents.get(call)
        if isinstance(parent, (ast.Call, ast.keyword, ast.Yield, ast.YieldFrom, ast.Starred)):
            continue  # handed to something that takes a coroutine
        if re.search(f"{_STARTED}$", name):
            put = parents.get(parent) if isinstance(parent, ast.SetComp) else parent
            if (isinstance(parent, ast.Expr) or getattr(parent, "attr", "") in _OF_A_TASK or parent in waited
                    or isinstance(parent, ast.DictComp) and call is parent.key
                    or isinstance(put, (ast.Assign, ast.AnnAssign)) and all(
                        t.id in tasks if isinstance(t, ast.Name) else _SAYS_TASK.search(_name(t, _LINKS) or "") for t in _targets(put))):
                continue
        if isinstance(parent, ast.withitem) and isinstance(parents.get(parent), ast.AsyncWith):
            continue  # `async with pool.acquire() as conn:` awaits the context manager's __aenter__
        if isinstance(parent, ast.AsyncFor) and call is parent.iter and name not in loops:
            continue  # `async for item in f():` steps through an async generator, which can't be awaited
        if isinstance(parent, (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.comprehension, ast.ListComp, ast.GeneratorExp)):
            continue  # collected, most likely for gather()
        if name.rpartition(".")[2][:1].isupper() and not isinstance(parent, ast.Expr):
            continue  # a class: its object can be of use without an await, as Scrapy's `Request` is
        hits.append(call)
    plain = _plain_calls(nodes, hits) if hits else set()
    return [call for call in hits if call not in plain]


# What can't be awaited, whatever it's made of.
_VALUES = (ast.Constant, ast.JoinedStr, ast.Compare, ast.BinOp, ast.UnaryOp, ast.Lambda, *_COLLECTIONS)


class _Edits(NamedTuple):
    """What the PR does to a file."""
    added: set[int]
    made_plain: set[int]  # the added lines where an `async def` becomes a `def`
    dropped: dict[int, set[str]]  # the names on the lines with an `await` that it removes, by where those were
    awaited: set[str]  # the ones that were awaited there
    given: set[str]  # the attributes, and the names outside functions, that get something else

    def touches(self, node: ast.AST) -> bool:
        return not self.added.isdisjoint(range(node.lineno, node.end_lineno + 1))


class _Functions:
    """The functions that calls in the PR's files go to. A PR that makes a
    plain `def` of `async def load` rightly drops the `await` before `load()`
    too. That's certain only when

    - the name can only mean that function: one of the same class or file, or
      one imported from another file of the PR,
    - it gives what `await load()` gave, as the PR changes nothing else about
      it, or each `return` in it gives a plain value, what the function was
      given, or the result of another such function,
    - nothing in the new code still awaits it, and it isn't given something
      to await."""

    def __init__(self, files: list[FileDiff], trees: dict[str, ast.Module]):
        self.files, self.trees = {file.path: file for file in files}, trees
        self._values: dict[str, Values] = {}
        self._unsure: dict[str, set[str]] = {}
        self._awaited: dict[ast.AST, set[str]] = {}
        self._edits: dict[str, _Edits] = {}
        self._known: dict[object, bool] = {}  # of functions, and of names in them. False at first, for one that depends on itself
        self._hands_on: set[ast.AST] = set()  # the functions that may give back what they're given
        self._made_async = {m[2] for file in files for _, text in file.added() if (m := _DEF.match(text)) and m[1]}

    def settled(self, path: str, call: ast.Call) -> bool:
        """Whether a call surely gives nothing to await."""
        try:
            found = self._function(path, call.func)
            return (found is not None and _self(_name(call.func)) not in self._awaits(found[0]) and self._gives_value(*found[1:])
                    and not self._given_waits(path, call))
        except RecursionError:
            return False

    def _read(self, path: str) -> Values:
        if path not in self._values:
            nodes = list(ast.walk(self.trees[path]))
            self._values[path] = Values(self.trees[path], "", lambda text: False)  # only its names are asked about, not its SQL
            # Methods that `self.load()` may not mean: something else is put in `self.load`, or a class that may be a subclass has an async one.
            self._unsure[path] = {f"self.{n.attr}" for n in nodes if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)}
            self._unsure[path] |= {f"self.{n.name}" for c in nodes if isinstance(c, ast.ClassDef) and c.bases
                                   for n in c.body if isinstance(n, ast.AsyncFunctionDef)}
        return self._values[path]

    def _awaits(self, scope: ast.AST) -> set[str]:
        if scope not in self._awaited:
            self._awaited[scope] = {_self(name) for name in _awaits(scope)}
        return self._awaited[scope]

    def _function(self, path: str, called: ast.expr) -> tuple[ast.AST, str, ast.AST] | None:
        """The function a call goes to: the scope here that has its name, its file and its node. None when that isn't certain."""
        values, name = self._read(path), _self(_name(called))
        scope: ast.AST | None = called
        if name.startswith("self."):
            while scope is not None and not isinstance(scope, ast.ClassDef):
                scope = values.parents.get(scope)
            if scope is None or name in self._unsure[path]:
                return None
            name = name.removeprefix("self.")
            bound = values.bound.get(scope, {}).get(name, [])
        elif isinstance(called, ast.Name):
            scope, bound = values._lookup(called)
        else:
            return None
        if len(bound) == 1 and isinstance(bound[0][1], ast.ImportFrom) and (other := self._imported(path, bound[0][1])):
            name = next(alias.name for alias in bound[0][1].names if (alias.asname or alias.name) == name)
            path, values = other, self._read(other)
            bound = values.bound.get(self.trees[path], {}).get(name, [])
        return (scope, path, bound[0][1]) if len(bound) == 1 and bound[0][0] == "def" and name not in values.rebound else None

    def _imported(self, path: str, node: ast.ImportFrom) -> str | None:
        """The file of the PR that an import reads: below the importing file's folder or one above it."""
        folders, module = path.split("/")[:-1], (node.module or "").split(".")
        starts = [folders[:len(folders) - node.level + 1]] if node.level else [folders[:n] for n in range(len(folders) + 1)]
        found = [name for start in starts for name in ("/".join([*start, *module]) + ".py", "/".join([*start, *module, "__init__.py"])) if name in self.trees]
        return found[0] if len(found) == 1 else None

    def _gives_value(self, path: str, function: ast.AST) -> bool:
        if function not in self._known:
            self._known[function] = False
            empty = all(isinstance(n, (ast.Pass, ast.Raise)) or isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) for n in function.body)
            # An empty one is there for a subclass to fill in, and a decorator can make anything of it.
            if isinstance(function, ast.FunctionDef) and not empty and all(_name(d) in ("staticmethod", "classmethod") for d in function.decorator_list):
                self._known[function] = all(self._is_value(path, function, n.value) for n in _own_body(function) if isinstance(n, ast.Return))
                if not self._known[function] and self._is_unchanged(path, function):
                    self._known[function] = True
                    self._hands_on.add(function)
        return self._known[function]

    def _is_value(self, path: str, function: ast.AST, node: ast.expr | None) -> bool:
        """Whether what an expression in a function gives surely can't be awaited."""
        if node is None or isinstance(node, _VALUES):
            return True
        if isinstance(node, (ast.IfExp, ast.BoolOp)):
            return all(self._is_value(path, function, part) for part in (node.values if isinstance(node, ast.BoolOp) else (node.body, node.orelse)))
        values = self._read(path)
        if isinstance(node, ast.Call):
            found = self._function(path, node.func)
            return (found is not None and self._gives_value(*found[1:]) and not self._given_waits(path, node)
                    and (found[2] not in self._hands_on or all(self._is_value(path, function, n) for arg in [*node.args, *node.keywords]
                                                               for n in ast.walk(arg) if isinstance(n, ast.Name))))
        scope, bound = values._lookup(node) if isinstance(node, ast.Name) else (None, [])
        if scope is not function:
            return False
        if (function, node.id) not in self._known:
            self._known[function, node.id] = False
            if any(kind == "param" for kind, _ in bound):
                self._hands_on.add(function)
            self._known[function, node.id] = all(kind == "def" or kind == "value" and self._is_value(path, function, value.value)
                                                 or kind == "param" and not any(node.id in names for names in self._dropped(path, function)) for kind, value in bound)
        return self._known[function, node.id]

    def _is_unchanged(self, path: str, function: ast.AST) -> bool:
        """Whether the PR only makes a function a plain one, and what's in it is what it was. Then it gives what `await` gave before."""
        edits = self._edited(path)
        return (function.lineno in edits.made_plain and edits.added.isdisjoint(range(function.body[0].lineno, function.end_lineno + 1))
                and not self._dropped(path, function)
                and not any(_self(_name(n)) in edits.given or isinstance(n, ast.Call) and self._waits(path, n) for n in ast.walk(function)))

    def _waits(self, path: str, call: ast.Call) -> bool:
        """Whether the file or the PR says that a call gives something to await."""
        found, name = self._function(path, call.func), _self(_name(call.func))
        if found and self._gives_value(*found[1:]):
            return False
        return (found is not None and isinstance(found[2], ast.AsyncFunctionDef) or name in self._awaits(self.trees[path])
                or name in self._edited(path).awaited or getattr(call.func, "attr", name) in self._made_async)

    def _given_waits(self, path: str, call: ast.Call) -> bool:
        """`self.load(self.fetch())`, whose own `await` may be the one that's missing."""
        return any(isinstance(n, ast.Call) and not isinstance(self._read(path).parents[n], ast.Await) and self._waits(path, n)
                   for arg in [*call.args, *call.keywords] for n in ast.walk(arg))

    def _dropped(self, path: str, function: ast.AST) -> list[set[str]]:
        """The names on each line with an `await` that the PR removed from a function. Those at its top come before its `def` line."""
        dropped = self._edited(path).dropped
        return [dropped[at] for at in range(function.lineno - 1, function.end_lineno + 1) if at in dropped]

    def _edited(self, path: str) -> _Edits:
        if path not in self._edits:
            edits = self._edits[path] = _Edits({number for number, _ in self.files[path].added()}, set(), {}, set(), set())
            for hunk in self.files[path].hunks:
                olds = [m for line in hunk.lines if line.kind == "-" and (m := _DEF.match(line.text))]
                was_async = {m[2] for m in olds if m[1]} - {m[2] for m in olds if not m[1]}
                edits.made_plain.update(line.new for line in hunk.lines if line.kind == "+" and (m := _DEF.match(line.text)) and not m[1] and m[2] in was_async)
                at = hunk.new_start
                for line in hunk.lines:
                    at = line.new or at
                    if line.kind == "-" and "await" in line.text:
                        edits.dropped.setdefault(at, set()).update(map(_self, re.findall(r"[A-Za-z_][\w.]*", line.text)))
                        edits.awaited.update(map(_self, _AWAITED.findall(line.text)))
            values = self._read(path)
            for scope, names in values.bound.items():
                if isinstance(scope, (ast.Module, ast.ClassDef)):
                    edits.given.update(name if isinstance(scope, ast.Module) else f"self.{name}" for name, bound in names.items()
                                       for _, value in bound if edits.touches(getattr(value, "of", value)))
            for n in values.parents:
                if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For)) and edits.touches(n):
                    edits.given.update(_self(_name(part)) for target in _targets(n) for part in ast.walk(target) if isinstance(part, ast.Attribute))
        return self._edits[path]


def _from_lines(removed: list[tuple[Hunk, set[str]]], added: set[int], budget: Iterator[int]) -> list[tuple[int, str]]:
    """No full text, so only the plainest case: in a hunk that shows it's
    inside an `async def`, an added line whose whole statement is a call
    (`f(...)`, `x = f(...)`, `return f(...)`) that a removed line of the
    same hunk awaited. A call nested in another (`create_task(f())`) or in a
    collection can't be told apart from one handed on, so it's left alone. On
    a line of its own it is when the lines it's in show that it's run."""
    hits = []
    for hunk, awaited in removed:
        if not awaited:
            continue
        in_async, at = "async def" in hunk.header, 0
        starts = {name.split("(")[0] for name in awaited}
        around: list[tuple[int, str]] = []  # the indents and ends of the lines that this one is in
        text = io.StringIO("\n".join(line.text for line in hunk.lines if line.kind != "-"))
        for line in hunk.lines:
            if line.kind == "-":
                continue
            if _ASYNC_DEF.match(line.text):
                in_async = True
            indent = len(line.text) - len(line.text.lstrip())
            while around and around[-1][0] >= indent and line.text.strip():
                around.pop()
            call = _STATEMENT.match(line.text) if line.new in added and in_async and "await" not in line.text else None
            whole, after = _expression(text, call, budget, at) if call and call[1] in starts else ("", "")
            name = next((name for name in accumulate(whole.split("()")[:-1][:_LINKS], "{}(){}".format) if name in awaited), None)
            if name and not (whole == f"{name}()" and after in (",", ")", "]", "for") and _RUNS_NEXT.search("".join(end for _, end in around[-2:]))):
                hits.append((line.new, name))
            if line.text.strip():
                around.append((indent, line.text.strip()[-100:]))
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
