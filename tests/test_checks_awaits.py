import difflib
import sys
import time

import pytest

from stratum_open.checks import awaits, run_checks
from stratum_open.diff import parse_diff
from stratum_open.policy import Policy


def added_file(path, text):
    """A diff adding every line of `text`, and the file's full text."""
    lines = text.strip("\n").split("\n")
    head = [f"diff --git a/{path} b/{path}", "new file mode 100644", "--- /dev/null", f"+++ b/{path}", f"@@ -0,0 +1,{len(lines)} @@"]
    return parse_diff("\n".join(head + [f"+{line}" for line in lines]) + "\n"), {path: "\n".join(lines) + "\n"}


def flagged(text, path="app.py"):
    files, contents = added_file(path, text)
    return [(f.line_start, f.title) for f in awaits.check(files, contents)]


def test_a_call_awaited_elsewhere_in_the_file_but_not_here_is_flagged():
    assert flagged("""
async def fetch(client):
    return await client.get("/a")

async def fetch_both(client):
    first = client.get("/b")
    return first
""") == [(5, "`client.get()` isn't awaited")]


def test_a_file_that_python_warns_about_puts_nothing_in_the_log(recwarn):
    assert flagged('import re\n\nasync def load():\n    return re.compile("\\d")\n') == []
    assert not recwarn.list


def test_awaited_handed_on_or_collected_calls_are_fine():
    assert flagged("""
import asyncio

async def job():
    await asyncio.sleep(1)

async def run(tasks):
    await job()
    task = asyncio.create_task(job())
    done = await asyncio.gather(job(), job())
    pending = [job() for _ in range(3)]
    later = job()
    await later
    return task, done, pending
""") == []


def test_async_with_and_a_coroutine_passed_to_an_awaited_call_are_fine():
    # `async with` awaits the context manager itself, and `wait_for(coro)` awaits the coroutine.
    assert flagged("""
import asyncio


class Repo:
    async def one(self):
        conn = await self.pool.acquire()
        return conn

    async def two(self):
        async with self.pool.acquire() as conn:
            return conn

    async def three(self):
        coro = self.fetch()
        return await asyncio.wait_for(coro, timeout=5)

    async def four(self):
        return await self.fetch()

    async def five(self):
        coro = self.fetch()
        return await asyncio.wait_for(fut=coro, timeout=5)
""") == []
    # Still a miss: a bare call, and a coroutine that's only returned.
    assert flagged("""
class Repo:
    async def one(self):
        return await self.pool.acquire()

    async def two(self):
        self.pool.acquire()
        coro = self.pool.acquire()
        return coro
""") == [(6, "`self.pool.acquire()` isn't awaited"), (7, "`self.pool.acquire()` isn't awaited")]


@pytest.mark.parametrize("line,expected", [
    ("self.task = asyncio.create_task(coro)", []),
    ("self.task = asyncio.get_running_loop().create_task(coro, name='poll')", []),
    ("self.task = tg.create_task(coro=coro)", []),
    ("hass.async_create_task(coro, 'poll')", []),
    ("self.task = ensure_future(coro_or_future=coro)", []),
    ("self.both = asyncio.gather(coro, self.other)", []),
    ("print(coro)", [3]),
    ("self.task = asyncio.create_task(self.run(coro))", [3]),
    ("self.task = asyncio.create_task(self.run(), name=coro)", [3]),
    ("self.both = asyncio.gather(*coro)", [3]),
    ("asyncio.wait_for(coro, 5)", [3]),
    ("self.stats().gather(coro)", [3]),
    ("self.repo.recreate_task(coro)", [3]),
])
def test_a_name_a_task_is_made_of_is_awaited_by_it(line, expected):
    assert [n for n, _ in flagged(f"""
class Poller:
    async def start(self, tg, hass):
        coro = self.poll()
        {line}

    async def once(self):
        return await self.poll()
""")] == expected


@pytest.mark.parametrize("line,expected", [
    ("return await (self.load() if fresh else self.cached())", []),
    ("return await (self.kept if fresh else (self.other or self.load()))", []),
    ("return await (fresh and self.load())", []),
    ("asyncio.create_task(self.load() if fresh else self.cached())", []),
    ("coro = self.load() if fresh else self.cached(); return await coro", []),
    ("coro = self.load() if fresh else self.cached(); return await asyncio.wait_for(coro, 5)", []),
    ("return self.load() if fresh else None", [3]),
    ("return await (self.kept if self.load() else self.other)", [3]),
    ("return await (self.load() and self.other)", [3]),
    ("return await (self.load() or self.other)", [3]),
    ("return await self.save(self.load() if fresh else None)", [3]),
    ("rows = self.load() if fresh else []; return rows", [3]),
    ("rows = self.load() if fresh else []; await self.save(rows)", [3]),
])
def test_a_call_in_a_conditional_is_awaited_when_the_whole_is(line, expected):
    assert [n for n, _ in flagged(f"""
class Store:
    async def get(self, fresh):
        {line}

    async def both(self):
        return await self.load(), await self.cached()
""")] == expected


@pytest.mark.parametrize("lines,expected", [
    (["jobs = {n: self.load(n) for n in names}", "return dict(zip(jobs, await asyncio.gather(*jobs.values())))"], []),
    (["return await asyncio.gather(*{self.load(n) for n in names})"], []),
    (["for job in asyncio.as_completed({self.load(n) for n in names}):", "    print(await job)"], []),
    (["jobs = {n: self.load(n) for n in names}", "return {n: await job for n, job in jobs.items()}"], []),
    (["jobs = [self.load(n) if n else self.other() for n in names]", "return await asyncio.gather(*jobs)"], []),
    (["for n in names:", "    job = self.load(n)", "    self.jobs.append(job)", "await asyncio.gather(*self.jobs)"], []),
    (["jobs = {}", "for n in names:", "    jobs[n] = self.load(n)", "await asyncio.gather(*jobs.values())"], []),
    (["rows = {n: self.load(n) for n in names}", "return rows"], [3]),
    (["return {self.load(n) for n in names}"], [3]),
    (["rows = {n: self.load(n) for n in names}", "for row in rows.values():", "    print(row)"], [3]),
    (["rows = [self.load(n) if n else None for n in names]", "await self.save(rows)"], [3]),
    (["for n in names:", "    row = self.load(n)", "    self.rows.append(row)", "await asyncio.gather(*self.jobs)"], [4]),
    (["rows = {}", "for n in names:", "    rows[n] = self.load(n)", "await self.save(rows)"], [5]),
    (["jobs = self.load(1)", "await asyncio.gather(*jobs)"], [3]),
    # The keys are what's run here, and `wait` takes no coroutines since Python 3.11.
    (["jobs = {n: self.load(n) for n in names}", "return await asyncio.gather(*jobs)"], [3]),
    (["return await asyncio.gather(*{n: self.load(n) for n in names})"], [3]),
    (["names[0] = {n: self.load(n) for n in names}", "return await asyncio.gather(*names[1].values())"], [3]),
    (["jobs = {self.load(n): n for n in names}", "return await asyncio.gather(*jobs.values())"], [3]),
    (["return await asyncio.wait({self.load(n) for n in names})"], [3]),
])
def test_a_collection_that_is_run_awaits_the_calls_in_it(lines, expected):
    body = "\n        ".join(lines)
    assert [n for n, _ in flagged(f"""
class Store:
    async def all(self, names):
        {body}

    async def get(self, n):
        return await self.load(n)
""")] == expected


def test_a_task_started_in_the_background_needs_no_await():
    """It runs either way. A task that's kept is another matter: its name may be used as the result."""
    assert flagged("""
async def run(hass):
    await hass.async_create_task(load())
    hass.async_create_task(load())
    rows = hass.async_create_task(load())
    hass.async_add_executor_job(read)
    await hass.async_add_executor_job(read)
    return rows
""") == [(4, "`hass.async_create_task()` isn't awaited"), (5, "`hass.async_add_executor_job()` isn't awaited")]
    # A to-do app's own `create_task` can be a coroutine itself.
    assert flagged("""
async def run(asyncio, repo):
    await asyncio.create_task(load())
    asyncio.create_task(load())
    await repo.create_task(load())
    repo.create_task(load())
""") == [(5, "`repo.create_task()` isn't awaited")]


@pytest.mark.parametrize("lines,expected", [
    (["task = asyncio.create_task(load())", "tasks.add(task)", "task.add_done_callback(tasks.discard)"], []),
    (["task = asyncio.create_task(load())", "yield", "task.cancel()"], []),
    (["one = asyncio.create_task(load())", "await asyncio.wait({one})"], []),
    (["task = asyncio.create_task(load())", "tasks[task] = 1"], []),
    (["self.task = asyncio.create_task(load())"], []),
    (["tasks[key] = asyncio.create_task(load())"], []),
    (["asyncio.create_task(load()).add_done_callback(log)"], []),
    (["await asyncio.wait({asyncio.create_task(load(n)): n for n in names})"], []),
    (["rows = asyncio.create_task(load())", "return len(rows)"], [4]),
    (["return asyncio.create_task(load())"], [4]),
    (["pending = {asyncio.create_task(load(n)) for n in names}", "await asyncio.wait(pending)"], []),
    (["self.rows = asyncio.create_task(load())", "return len(self.rows)"], [4]),
    (["row = asyncio.create_task(load())", "tasks.append(row.id)"], [4]),
    (["key = asyncio.create_task(load())", "return names[key]"], [4]),
    (["return asyncio.create_task(load()).rows"], [4]),
    (["rows = {n: asyncio.create_task(load(n)) for n in names}", "return rows"], [4]),
])
def test_a_task_that_is_kept_as_one_needs_no_await(lines, expected):
    body = "".join(f"    {line}\n" for line in lines)
    assert [line for line, _ in flagged(f"async def run(self, tasks, names):\n    await asyncio.create_task(load())\n\n{body}")] == expected


@pytest.mark.parametrize("lines,expected", [
    (["if inspect.iscoroutinefunction(h):", "    return await h(1)", "else:", "    return h(1)"], []),
    (["if iscoroutinefunction(h):", "    return await h(1)", "return h(1)"], []),
    (["return await h(1) if is_async_callable(h) else h(1)"], []),
    (["if not asyncio.iscoroutinefunction(h) and self.ready:", "    return h(1)", "return await h(1)"], []),
    (["if iscoroutinefunction(h) or iscoroutinefunction(h.__call__):", "    return await h(1)", "with self.lock:", "    return h(1)"], []),
    (["if iscoroutinefunction(h):", "    return h(1)", "return await h(1)"], [4]),
    (["if iscoroutinefunction(h) and self.ready:", "    return await h(1)", "return h(1)"], [5]),
    (["if iscoroutinefunction(self.g):", "    await h(1)", "else:", "    h(1)"], [6]),
    (["if iscoroutinefunction(h):", "    await h(1)", "h(1)"], [5]),
    (["if iscoroutinefunction(h):", "    await h(1)", "else:", "    h = sync_to_async(h)", "    h(1)"], [7]),
    (["if self.ready:", "    return await h(1)", "return h(1)"], [5]),
    (["if iscoroutinefunction(h.run):", "    await h.run(1)", "else:", "    h = h.inner", "    h.run(1)"], [7]),
    # A flag that says so, for what's awaited on its other side.
    (["if is_sync:", "    r = h(1)", "else:", "    r = await h(1)", "return r"], []),
    (["if self._is_async:", "    return await h(1)", "return h(1)"], []),
    (["if not is_coroutine:", "    return h(1)", "return await h(1)"], []),
    (["return await h(1) if self.async_ else h(1)"], []),
    (["if isinstance(h, httpx.AsyncClient):", "    r = await h.get(1)", "else:", "    r = h.get(1)", "return r"], []),
    (["if is_async:", "    return h(1)", "return await h(1)"], [4]),
    (["if is_async:", "    await h(1)", "else:", "    self.g(1)", "await self.g(1)"], [6]),
    (["if isinstance(h, AsyncClient):", "    await self.g(h)", "else:", "    self.g(h)"], [6]),
    (["if is_async and self.ready:", "    return await h(1)", "return h(1)"], [5]),
])
def test_a_function_that_was_found_not_to_be_a_coroutine_function_needs_no_await(lines, expected):
    assert [n for n, _ in flagged("class Hooks:\n    async def call(self, h):\n        " + "\n        ".join(lines))] == expected


def test_async_for_steps_through_an_async_generator():
    # A decorator for both kinds: awaiting `func()` in the loop would be the error.
    decorator = """
def traced(func):
    async def run(*args):
        return await func(*args)

    async def stream(*args):
        async for item in func(*args):
            yield item

    return stream if inspect.isasyncgenfunction(func) else run
"""
    assert flagged(decorator) == []
    assert flagged(decorator.replace("async for item in func(*args):", "for item in func(*args):")) == [(6, "`func()` isn't awaited")]


def test_an_await_dropped_from_an_async_for_is_still_flagged():
    def edit(old):
        return parse_diff(f"diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1,3 +1,3 @@ async def ask(q):\n async def ask(q):\n-{old}\n"
                          "+    async for part in client.stream(q):\n         print(part)\n")

    text = {"app.py": "async def ask(q):\n    async for part in client.stream(q):\n        print(part)\n"}
    assert [f.line_start for f in awaits.check(edit("    async for part in await client.stream(q):"), text)] == [2]
    assert [f.line_start for f in awaits.check(edit("    async for part in (await client.stream(q)):"), text)] == [2]
    # The method became an async generator: nothing is left to await.
    assert awaits.check(edit("    for part in await client.stream(q):"), text) == []

    text = "async def ask(q):\n    async for part in (\n        client.stream(q)\n    ):\n        print(part)\n"
    split = parse_diff("diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1,5 +1,5 @@\n async def ask(q):\n     async for part in (\n"
                       "-        await client.stream(q)\n+        client.stream(q)\n     ):\n         print(part)\n")
    assert [f.line_start for f in awaits.check(split, {"app.py": text})] == [3]


@pytest.mark.parametrize("loop,expected", [
    ("    async for part in await db.stream(1):\n        print(part)", [6]),
    ("    return [part async for part in (await db.stream(1))]", [5]),
    # Either says nothing about a loop: a list of rows is awaited, and asyncpg's cursor() can be awaited or looped over.
    ("    return [part for part in await db.stream(1)]", []),
    ("    return await db.stream(1)", []),
])
def test_async_for_over_a_call_that_another_loop_of_the_file_awaits_is_flagged(loop, expected):
    text = f"async def first(db):\n{loop}\n\nasync def second(db):\n    async for part in db.stream(2):\n        print(part)\n"
    assert [line for line, _ in flagged(text)] == expected


def test_sync_functions_and_nested_sync_defs_are_left_alone():
    assert flagged("""
async def save(store, item):
    await store.put(item)

def save_sync(store, item):
    store.put(item)

async def outer(store):
    def callback(item):
        store.put(item)
    await store.put(1)
    return callback
""") == []


def test_an_object_that_can_be_awaited_neednt_be():
    # Scrapy's `await Request(url)` gives the response, and the `Request` itself is what a spider mostly hands on.
    assert flagged("""
async def parse(self, response):
    page = await Request(response.url)
    request = Request(response.url, priority=1)
    request.meta["page"] = page
    return Request(page.url)
""") == []
    assert flagged("""
async def parse(self, response):
    page = await Request(response.url)
    Request(page.url)
""") == [(3, "`Request()` isn't awaited")]


def test_self_attributes_count_only_within_their_own_class():
    # One class's `self._file` is an async file, the other's a plain one: a
    # call in the second isn't missing an await just because the first awaits.
    assert flagged("""
class AsyncStream:
    async def close(self):
        await self._file.close()

class SyncStream:
    async def close(self):
        self._file.close()
""") == []
    assert flagged("""
class Stream:
    async def read(self):
        return await self._file.read()

    async def close(self):
        self._file.read()
""") == [(6, "`self._file.read()` isn't awaited")]


def test_a_call_the_prs_removed_line_awaited_counts_without_the_full_text():
    diff = "\n".join([
        "diff --git a/app.py b/app.py", "--- a/app.py", "+++ b/app.py",
        "@@ -10,3 +10,3 @@ async def export(self, item):",
        "     if self.ready:",
        "-        await self.lock.acquire()",
        "+        self.lock.acquire()",
        "     return item",
    ]) + "\n"
    findings = awaits.check(parse_diff(diff))
    assert [(f.line_start, f.rule) for f in findings] == [(11, "code/missing-await")]


def edited(old, new, header="async def run(self):"):
    """A diff of one hunk that turns `old` into `new`, both given as lines."""
    lines = [f"-{line}" for line in old] + [f"+{line}" for line in new]
    return parse_diff("\n".join(["diff --git a/app.py b/app.py", "--- a/app.py", "+++ b/app.py",
                                 f"@@ -2,{len(old)} +2,{len(new)} @@ {header}", *lines]) + "\n")


@pytest.mark.parametrize("old", [
    ["    return await s.store(w).get(x)"],
    ["    return await s.store(w)[x]"],
    ["    return await s.store(w)(x)"],
    ["    return await s.store(')', w).get(x)"],
    ["    return await s.store((w or {})['a']).get(x)"],
    ["    return await s.store(", "        w,  # the store's :)", "    ).get(x)"],
    ["    return (await s.store(w)", "        .get(x))"],
    ["    return await s.store(rb'\\')', w) \\", "        .get(x)"],
    pytest.param(["    return await s.store(f\"{w[\")\"]}\").get(x)"], marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="new in Python 3.12")),
    ["    async for x in await s.store(w).list():", "        pass"],
])
def test_a_call_the_removed_line_only_starts_from_isnt_awaited(old):
    """`await s.store(w).get(x)` awaits what `get` gives. `s.store()` is an ordinary call, there and in the new code."""
    new = ["    store = s.store(w)", "    async for y in s.store(w):", "        pass", "    return await s.store(w).get(y)"]
    files = edited(old, new)
    text = "\n".join(["async def run(self):", *new]) + "\n"
    assert awaits.check(files, {"app.py": text}) == [] and awaits.check(files) == []


@pytest.mark.parametrize("old", [
    ["    return await s.store(w)"],
    ["    return (await s.store(w)).get(x)"],
    ["    return [await s.store(w), (y)]"],
    ["    await s.store(')', w)  # .get(x)"],
    ["    await s.store(", "        w,", "    )", "    (a or b).get(x)"],
    ["    await s.store(a).get(x)", "    await s.store(w)"],
    ["    x = await s.store(w) if w else (y)"],
    ["    x = await s.store(w) or [y]"],
])
def test_a_call_the_removed_line_awaited_whole_still_counts(old):
    new = ["    store = s.store(w)"]
    files = edited(old, new)
    assert [f.line_start for f in awaits.check(files, {"app.py": "async def run(self):\n    store = s.store(w)\n"})] == [2]
    assert [f.line_start for f in awaits.check(files)] == [2]


@pytest.mark.parametrize("old,new,called", [
    ("x = await s.store(w).get(y)", "x = s.store(w).get(y)", "s.store().get"),
    ("return await db.table(w).select(y)[0].all()", "return db.table(y).select(w)[1].all()", "db.table().select()[].all"),
    ("await handler(w)(y)", "handler(w)(y)", "handler()"),
    ("x = (await s.store(w).get(y)).rows", "x = s.store(w).get(y).rows", "s.store().get"),
    ("x = (await s.store(w)).get(y)", "x = s.store(w).get(y)", "s.store"),
])
def test_a_chain_of_calls_is_awaited_by_its_last_one(old, new, called):
    files = edited([f"    {old}"], [f"    {new}"])
    for contents in ({"app.py": f"async def run(self):\n    {new}\n"}, None):
        assert [(f.line_start, f.title) for f in awaits.check(files, contents)] == [(2, f"`{called}()` isn't awaited")]


@pytest.mark.parametrize("new,expected", [
    (["x = await s.store(w).get(y)"], []),
    (["x = await asyncio.gather(s.store(w).get(y), s.store(y).get(w))"], []),
    (["jobs = [s.store(w).get(y) for y in ys]", "await asyncio.gather(*jobs)"], []),
    (["x = s.store(w).get(y)", "return await x"], []),
    # What takes it may need the value: that a removed line awaited it is all there is to go by.
    (["rows = dict(s.store(w).get(y))"], [2]),
    (["x = s.store(w).get(y)", "await self.save(x)"], [2]),
    (["async with s.store(w).get(y) as x:", "    pass"], [2]),
])
def test_a_chain_of_calls_a_removed_line_awaited_has_to_be_run(new, expected):
    new = [f"    {line}" for line in new]
    files = edited(["    x = await s.store(w).get(y)"], new)
    assert [f.line_start for f in awaits.check(files, {"app.py": "\n".join(["async def run(self):", *new, ""])})] == expected


def test_a_removed_await_can_end_on_a_line_the_pr_keeps():
    def diff(end):
        return parse_diff("\n".join([
            "diff --git a/app.py b/app.py", "--- a/app.py", "+++ b/app.py", "@@ -2,3 +2,3 @@ async def run(self):",
            "-    x = await s.store(", "+    x = s.store(", "         w,", f"     {end}",
        ]) + "\n")
    assert [f.title for f in awaits.check(diff(")"))] == ["`s.store()` isn't awaited"]
    assert [f.title for f in awaits.check(diff(").get(y)"))] == ["`s.store().get()` isn't awaited"]


def test_a_removed_await_can_end_below_its_hunk():
    """The file's text says how the call goes on there. Without it, the await still counts."""
    files = parse_diff("""\
diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -2,4 +2,4 @@ async def run(self):
-    x = await s.store(
+    x = s.store(
         a,
         b,
         c,
@@ -9 +9 @@
-    return y
+    return x
""")
    for end, called in ((")", "s.store"), (").get(y)", "s.store().get")):
        text = f"async def run(self):\n    x = s.store(\n        a,\n        b,\n        c,\n        d,\n    {end}\n\n    return x\n"
        assert [f.title for f in awaits.check(files, {"app.py": text})] == [f"`{called}()` isn't awaited"]
    assert [f.line_start for f in awaits.check(files)] == [2]


@pytest.mark.parametrize("old", [
    [f"    await s.store{i}(" for i in range(20_000)],
    [f'    await s.store{i}(""""\\' for i in range(20_000)],  # each string goes on in the next line, and hides its brackets
    ["    " + "".join(f"await s.store{i}(w), " for i in range(40_000))],
], ids=["never end", "never end, in strings", "one line"])
def test_thousands_of_removed_awaits_are_read_quickly(old):
    files = edited(old, ["    s.store1(w)"])
    started = time.monotonic()
    assert [f.line_start for f in awaits.check(files, {"app.py": "async def run(self):\n    s.store1(w)\n"})] == [2]
    assert time.monotonic() - started < 20  # about 1 s; reading each of them to the end takes minutes


def test_a_call_after_thousands_of_branches_is_read_quickly():
    branches = [f"    elif iscoroutinefunction(f{i}): f{i}()" for i in range(2_000)]
    text = "\n".join(["async def run(self):", "    if w: await s.store(w)", *branches, "    s.store(w)"]) + "\n"
    started = time.monotonic()
    assert [n for n, _ in flagged(text)] == [2003]
    assert time.monotonic() - started < 5  # about 0.1 s; walking what's below each of them takes 10 s


def changed(files):
    """The lines flagged by a diff of whole files, each given as its (old, new) text."""
    diff, contents = "", {}
    for path, (old, new) in files.items():
        body = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}"))
        diff, contents[path] = f"{diff}diff --git a/{path} b/{path}\n{body}", new
    return [f.line_start for f in awaits.check(parse_diff(diff), contents)]


LOAD = ("class Store:\n    async def load(self, key=None):\n        {}\n", "    async def run(self):\n        rows = await self.load()\n        return rows\n")


@pytest.mark.parametrize("old,new,flagged", [
    ("return self.db.rows()", "return self.db.rows()", False),
    ("rows = parse(self.path)\n        return rows", "rows = parse(self.path)\n        return rows", False),
    ("return key or [await self.one()]", "return key or [self.one()]", True),
    ("return key", "return key", False),
    ("return [await self.one()]", "return [self.one()]", False),
    ("return await self.fetch()", "yield self.fetch()", False),
    ("return await self.make()", "def get():\n            return self.fetch()\n        return get", False),
    ("await self.one()", "self.one()", False),
    ("return await self.other()", "rows = self.other() if self.ok else None\n        return rows", False),
    # What it returns may be something to await: a coroutine, or a call that wasn't there.
    ("return await self.fetch()", "return self.fetch()", True),
    ("return self.fetch()", "return self.fetch()", True),
    ("return await self.db.rows()", "return self.db.rows()", True),
    ("task = self.db.rows()\n        return await task", "task = self.db.rows()\n        return task", True),
    ("task = self.db.rows()\n        task = await wait_for(task, 5)\n        return task", "task = self.db.rows()\n        return task", True),
    ("self.kept = await self.fetch()\n        return self.kept", "self.kept = self.fetch()\n        return self.kept", True),
    ("return self.db.rows()", "return self.db.all()", True),
    ("rows = await self.fetch()\n        first = rows\n        return first[0]", "rows = self.fetch()\n        first = rows\n        return first[0]", True),
    ("get = self.rows\n        return get()", "get = lambda: self.fetch()\n        return get()", True),
    ("raise NotImplementedError", "raise NotImplementedError", True),
    ("rows = parse(self.path)\n        await sleep(1)\n        return rows", "rows = parse(self.path)\n        return rows", True),
    ("rows = [await self.fetch()]\n        return rows[0]", "rows = [self.fetch()]\n        return rows[0]", True),
    ("key = await wait_for(key, 5)\n        return key", "return key", True),
    ("return parse(\n            await self.fetch())", "return parse(\n            self.fetch())", True),
    ("return await self.same(await self.fetch())", "return self.same(self.fetch())", True),
    ("rows = await self.fetch()\n        return await self.same(rows)", "rows = self.fetch()\n        return self.same(rows)", True),
    ("n = [key]\n        return await self.same(n)", "n = [key]\n        return self.same(n)", False),
])
def test_a_method_the_pr_makes_a_plain_one_needs_no_await(old, new, flagged):
    rest = ("\n    async def fetch(self):\n        return 1\n\n    def other(self):\n        return 2\n\n    def one(self):\n        self.n = 1\n\n"
            "    def same(self, rows):\n        return rows\n\n")
    before, after = LOAD[0].format(old) + rest + LOAD[1], LOAD[0].format(new) + rest + LOAD[1]
    after = after.replace("async def load", "def load").replace("await self.load()", "self.load()")
    assert changed({"app.py": (before, after)}) == ([after[:after.index("= self.load()")].count("\n") + 1] if flagged else [])


@pytest.mark.parametrize("extra", [
    "    async def again(self):\n        return await self.load()\n",
    "\nclass Sub(Store):\n    async def load(self):\n        return 2\n",
    "\nclass Mid(Store):\n    pass\n\nclass Low(Mid):\n    async def load(self):\n        return 2\n",
    "    def swap(self, load):\n        self.load = load\n",
    "\ndef swap(store, load):\n    store.load = load\n",
    "    async def raw(self):\n        return await self.db.rows()\n",
    "    if WINDOWS:\n        async def load(self):\n            return 2\n",
])
def test_a_plain_method_that_may_still_be_awaited_needs_one(extra):
    before = LOAD[0].format("return self.db.rows()") + "\n" + LOAD[1] + extra
    after = before.replace("class Store:\n    async def", "class Store:\n    def").replace("rows = await", "rows =")
    assert changed({"app.py": (before, after)}) == [6]


@pytest.mark.parametrize("returned,extra", [
    ("self.db.rows()", "    def open(self):\n        self.db = {}\n"),
    ("self.kept['a']", "    def open(self):\n        self.kept['a'] = {}\n"),
    ("self.kept", "    @property\n    def kept(self):\n        return {}\n"),
    ("CLIENT.rows()", "\nCLIENT = {}\n"),
])
def test_a_plain_method_gives_something_else_when_a_name_in_it_does(returned, extra):
    before = LOAD[0].format(f"return {returned}") + "\n" + LOAD[1] + extra
    after = before.replace("async def load", "def load").replace("rows = await", "rows =")
    assert changed({"app.py": (before.format("db()"), after.format("db()"))}) == []
    assert changed({"app.py": (before.format("db()"), after.format("adb()"))}) == [6]


def test_a_plain_method_that_passes_on_a_coroutine_needs_an_await():
    """`parsed` gives what it gave, but not when it's given something else."""
    before = LOAD[0].format("rows = await self.fetch()\n        return await self.parsed(rows)") + """
    async def fetch(self):
        return 1

    async def parsed(self, rows):
        return parse(rows)

""" + LOAD[1]
    after = before.replace("async def load", "def load").replace("async def parsed", "def parsed").replace("await ", "")
    assert changed({"app.py": (before, after)}) == [13]


def test_a_plain_method_given_something_to_await_needs_a_look():
    """`self.load(self.fetch())`: its own `await` is gone too."""
    before = LOAD[0].format("return [key]") + "\n    async def fetch(self):\n        return 1\n\n" + LOAD[1].replace("load()", "load({})")
    after = before.replace("async def load", "def load").replace("rows = await", "rows =")
    for old, new, expected in (("await self.fetch()", "self.fetch()", [9]), ("await db.rows()", "db.rows()", [9]),
                               ("await self.fetch()", "await self.fetch()", []), ("len(db)", "len(db)", [])):
        assert changed({"app.py": (before.format(old), after.format(new))}) == expected


def test_a_plain_method_says_nothing_about_another_class_or_a_decorated_one():
    before = LOAD[0].format("return self.db.rows()") + "\n" + LOAD[1]
    for other, line in ((before.replace("Store", "Other"), 14), ("", 0)):
        after = before.replace("async def load", "def load").replace("await self.load()", "self.load()")
        assert changed({"app.py": (before + "\n" + other, after + "\n" + other.replace("await self", "self"))}) == ([line] if line else [])
    wrapped = before.replace("    async def load", "    @retried\n    async def load")
    assert changed({"app.py": (wrapped, wrapped.replace("async def load", "def load").replace("await self.load()", "self.load()"))}) == [7]


FUNCTION = "{}async def load(n):\n    return rows(n)\n"
CALLER = "{}\nasync def run(n{}):\n    return await load(n)\n"


@pytest.mark.parametrize("importing,files,flagged", [
    ("", {}, False),
    ("from db.store import load\n", {"src/db/store.py": ""}, False),
    ("from .db.store import load\n", {"src/db/store.py": ""}, False),
    ("from ..db import load\n", {"db/__init__.py": ""}, False),
    ("from db.store import load\n", {"src/db/other.py": ""}, True),
    ("from db.store import load\n", {"lib/db/store.py": ""}, True),
    ("from db.store import load\n", {"src/db/store.py": "", "db/store.py": ""}, True),
    ("from db.store import load\n", {"src/db/store.py": "@cached\n"}, True),
])
def test_a_function_the_pr_makes_a_plain_one_needs_no_await(importing, files, flagged):
    """In the same file, or in another one of the PR that it's imported from."""
    def sync(text):
        return text.replace("async def load", "def load").replace("await ", "")
    own = CALLER.format(importing or FUNCTION.format(""), "")
    texts = {"src/app.py": own, **{path: FUNCTION.format(head) for path, head in files.items()}}
    assert changed({path: (text, sync(text)) for path, text in texts.items()}) == ([4] if flagged else [])


@pytest.mark.parametrize("parameter,extra", [(", load", ""), ("", "\ndef swap(other):\n    global load\n    load = other\n")])
def test_a_name_that_may_be_something_else_isnt_the_function(parameter, extra):
    before = CALLER.format(FUNCTION.format(""), parameter) + extra
    assert changed({"app.py": (before, before.replace("async def load", "def load").replace("await ", ""))}) == [5]


def test_a_function_that_was_a_plain_one_already_still_needs_its_await():
    before = FUNCTION.format("").replace("async ", "") + CALLER.format("", "")
    assert changed({"app.py": (before, before.replace("await ", ""))}) == [5]
    # Each returns what the next gives: too many to follow.
    chain = "".join(f"def load{n}():\n    return load{n + 1}()\n" for n in range(3000))
    before = chain + "def load3000():\n    return 1\nasync def run():\n    await load0()\n"
    assert changed({"app.py": (before, before.replace("await ", ""))}) == [6004]


def test_a_method_that_passes_on_what_may_be_async_now_needs_its_await():
    before = LOAD[0].format("return self.db.rows()") + "\n" + LOAD[1]
    after = before.replace("class Store:\n    async def", "class Store:\n    def").replace("rows = await", "rows =")
    database = "class Db:\n    {}def rows(self):\n        return 1\n"
    assert changed({"app.py": (before, after), "db.py": (database.format(""), database.format("async "))}) == [6]
    # `load` was a plain method here: the async one that's gone was another class's.
    gone = "class Gone:\n    async def load(self):\n        return 1\n\n"
    before = gone + before.replace("async def load(self", "def load(self")
    assert changed({"app.py": (before, before[len(gone):].replace("key=None", "key=0").replace("rows = await", "rows ="))}) == [6]


def test_a_plain_function_inside_another_isnt_the_one_awaited_elsewhere():
    def text(value):
        return f"""
async def one():
    async def add():
        await sleep(1)
    await add()

async def two():
    def add():
        {value}
    add()
"""
    assert flagged(text("rows.append(1)")) == [] and [n for n, _ in flagged(text("return sleep(1)"))] == [9]


def test_a_parameter_or_a_variable_is_another_function_in_each_that_has_it():
    assert flagged("""
async def call(func, client):
    await client.get(1)
    return await func()

async def call_plain(func, client):
    client.get(1)
    return func()

def timed(func):
    async def wrapper():
        return func()
    return wrapper

async def call_twice(func):
    async def first():
        await func()
    func()

async def call_all(hooks):
    for hook in hooks:
        await hook()

async def call_all_plain(hooks):
    for hook in hooks:
        hook()

async def load():
    await fetch()

async def load_later():
    def through(fetch):
        return fetch
    fetch()
""") == [(6, "`client.get()` isn't awaited"), (17, "`func()` isn't awaited"), (33, "`fetch()` isn't awaited")]
    files = edited(["    return await func()"], ["    return func()"])
    assert [f.line_start for f in awaits.check(files, {"app.py": "async def call(func):\n    return func()\n"})] == [2]


def test_unparseable_files_and_other_languages_are_skipped():
    assert flagged("async def broken(:\n    await x()\n    x()\n") == []
    assert flagged("async function f() { await g(); g(); }", path="app.js") == []


def test_a_file_too_deep_to_parse_is_skipped_without_an_error():
    # One long generated expression: ast.parse raises RecursionError past ~3000 terms.
    files, _ = added_file("gen.py", "TOTAL = 1\nasync def f():\n    await g()\n")
    contents = {"gen.py": "TOTAL = " + " + ".join(["1"] * 3100) + "\n"}
    assert [f.rule for f in run_checks(files, Policy(), contents=contents) if f.rule == "checks/error"] == []


def test_async_defs_inside_loops_handlers_and_matches_are_checked():
    assert flagged("""
try:
    import uvloop
except ImportError:
    async def a(client):
        await client.close()
        client.close()
for _ in range(1):
    async def b(client):
        await client.close()
        client.close()
while False:
    async def c(client):
        await client.close()
        client.close()
match 1:
    case 1:
        async def d(client):
            await client.close()
            client.close()
""") == [(n, "`client.close()` isn't awaited") for n in (6, 10, 14, 19)]


def test_async_defs_inside_except_star_are_checked():
    assert flagged("""
try:
    async def a(client):
        await client.close()
        client.close()
except* ValueError:
    pass
""") == [(4, "`client.close()` isn't awaited")]


def test_async_defs_inside_async_for_are_checked():
    assert flagged("""
async def outer(stream):
    async for _ in stream:
        async def a(client):
            await client.close()
            client.close()
""") == [(5, "`client.close()` isn't awaited")]


def test_it_runs_with_the_other_checks():
    files, contents = added_file("app.py", "async def a(s):\n    await s.send()\n    s.send()\n")
    rules = [f.rule for f in run_checks(files, Policy(), contents=contents)]
    assert "code/missing-await" in rules


def test_touches_async():
    files, _ = added_file("app.py", "async def a():\n    pass\n")
    assert awaits.touches_async(files[0])
    files, _ = added_file("app.py", "def a():\n    pass\n")
    assert not awaits.touches_async(files[0])


def test_a_removed_self_await_counts_only_in_the_class_its_hunk_is_in():
    # The PR drops `await self._file.close()` from AsyncStream and adds a
    # plain `self._file.close()` to SyncStream: the second isn't missing one.
    new = "\n".join([
        "class AsyncStream:",
        "    async def close(self):",
        "        pass",
        "",
        "class SyncStream:",
        "    async def close(self):",
        "        self._file.close()",
    ])
    diff = "\n".join([
        "diff --git a/app.py b/app.py", "--- a/app.py", "+++ b/app.py",
        "@@ -1,3 +1,3 @@", " class AsyncStream:", "     async def close(self):", "-        await self._file.close()", "+        pass",
        "@@ -5,3 +5,3 @@", " class SyncStream:", "     async def close(self):", "-        pass", "+        self._file.close()",
    ]) + "\n"
    assert awaits.check(parse_diff(diff), {"app.py": new + "\n"}) == []
    # Within the same class it still counts.
    same = "\n".join([
        "diff --git a/app.py b/app.py", "--- a/app.py", "+++ b/app.py",
        "@@ -1,3 +1,3 @@", " class Stream:", "     async def close(self):", "-        await self._file.close()", "+        self._file.close()",
    ]) + "\n"
    text = "class Stream:\n    async def close(self):\n        self._file.close()\n"
    assert [f.line_start for f in awaits.check(parse_diff(same), {"app.py": text})] == [3]


def test_without_the_full_text_a_call_handed_on_or_collected_is_left_alone():
    def diff(added):
        return parse_diff("\n".join([
            "diff --git a/app.py b/app.py", "--- a/app.py", "+++ b/app.py",
            "@@ -10,2 +10,2 @@ async def run(self):", "-    await job()", f"+    {added}", "     return None",
        ]) + "\n")
    for added in ("task = asyncio.create_task(job())", "await asyncio.gather(job())", "jobs = [job()]", "log(job())"):
        assert awaits.check(diff(added)) == [], added
    for added in ("job()", "result = job()", "return job()"):
        assert [f.line_start for f in awaits.check(diff(added))] == [10], added


@pytest.mark.parametrize("before,call,after,flagged", [
    (["a, b = await asyncio.gather("], "job(),", "    other(),", False),
    (["a, b = await asyncio.gather(", "    other(),", ""], "job(", "    1))", False),
    (["await wait_for("], "job(), timeout=30", ")", False),
    (["task = tg.create_task("], "coro=job()", ")", False),
    (["await asyncio.gather(*("], "job(n)", "for n in range(5)))", False),
    (["await asyncio.gather(", "  *["], "job(n)", "  for n in range(5)])", False),
    # Not run by what it's in, or not itself.
    (["log("], "job(),", ")", True),
    (["rows = await ("], "job()", ").all()", True),
    (["self.gather("], "job()", ")", True),
    (["await asyncio.gather("], "job().rows,", ")", True),
    (["await asyncio.gather("], "job() or other(),", ")", True),
    (["await asyncio.gather(", "    a)", "if a:"], "job()", "return a", True),
])
def test_without_the_full_text_an_argument_on_its_own_line_can_be_run(before, call, after, flagged):
    new = [*before, f"    {call}", after]
    files = edited(["    await job()"], [f"    {line}" for line in new])
    assert [f.line_start for f in awaits.check(files)] == ([len(before) + 2] if flagged else [])


def sync_flagged(text):
    files, contents = added_file("app.py", text)
    return sorted((f.line_start, f.rule) for f in awaits.check_sync_files(files, contents))


def test_awaiting_a_plain_file_from_open_is_flagged():
    # The shape that shipped in encode/httpx#3670: a plain file awaited like an async one.
    assert sync_flagged("""
class MultiPartStream:
    async def read(self):
        if self._fin is None:
            self._fin = open(self._path, "rb")
        chunk = await self._fin.read(65536)
        await self._fin.close()
        return chunk

async def dump(path):
    with open(path) as f:
        return await f.read()
""") == [(5, "code/await-sync-file"), (6, "code/await-sync-file"), (11, "code/await-sync-file")]


def test_files_from_an_async_open_are_left_alone():
    assert sync_flagged("""
import aiofiles

async def dump(path):
    async with aiofiles.open(path) as f:
        return await f.read()
""") == []
    assert sync_flagged("""
from anyio import open_file as open

async def dump(path):
    f = open(path)
    return await f.read()
""") == []
    assert sync_flagged("""
class Stream:
    def __init__(self, fin):
        self._fin = fin

    async def read(self):
        return await self._fin.read()
""") == []


def test_a_plain_file_in_one_function_says_nothing_about_another():
    assert sync_flagged("""
def save(path):
    with open(path) as f:
        f.write("x")

async def load(path):
    async with anyio.open_file(path) as f:
        return await f.read()
""") == []


def test_a_name_rebound_to_something_else_is_no_longer_a_plain_file():
    assert sync_flagged("""
async def load(path):
    f = open(path)
    f = anyio.wrap_file(f)
    return await f.read()
""") == []
