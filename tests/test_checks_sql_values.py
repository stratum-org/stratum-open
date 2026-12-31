"""SQL put together from a Python file's own constants, numbers and quoted values isn't reported, and any other is."""

import time

import pytest

from stratum_open.checks import patterns
from stratum_open.diff import parse_diff
from stratum_open.policy import Checks, Policy
from stratum_open.runner import to_read


def new_file(text, path="app/db.py"):
    lines = text.strip("\n").split("\n")
    head = [f"diff --git a/{path} b/{path}", "new file mode 100644", "--- /dev/null", f"+++ b/{path}", f"@@ -0,0 +1,{len(lines)} @@"]
    return parse_diff("\n".join(head + [f"+{line}" for line in lines]) + "\n")


def flagged(text, path="app/db.py"):
    return [f.line_start for f in patterns.check(new_file(text, path)) if f.rule == "code/sql"]


QUOTE = """
def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"
"""


@pytest.mark.parametrize("text", [
    # The file's own constants, and what's made of them.
    """
TABLE = "users"
def rows(cur):
    cur.execute(f"SELECT * FROM {TABLE}")
""", """
COLUMNS = ("id", "name")
def rows(cur, user):
    cur.execute(f"SELECT {', '.join(COLUMNS)} FROM users WHERE id = ?", (user,))
""", """
COLUMNS = ("id", "name")
def rows(cur):
    columns = ", ".join(f"u.{c} AS {c}" for c in COLUMNS)
    cur.execute(f"SELECT {columns} FROM users u")
""", """
def clear(cur, room):
    for table in ("events", "rooms"):
        cur.execute("DELETE FROM %s WHERE room = ?" % (table,), (room,))
""", """
def rows(cur, newest):
    cur.execute(f"SELECT * FROM users ORDER BY id {'DESC' if newest else 'ASC'}")
""", """
ORDERS = {"new": "id DESC", "old": "id"}
def rows(cur, order):
    cur.execute(f"SELECT * FROM users ORDER BY {ORDERS.get(order, 'id')}")
    cur.execute(f"SELECT * FROM users ORDER BY {ORDERS[order]}")
    by = ORDERS[order]
    check(by)
    cur.execute(f"SELECT * FROM users WHERE a = %s AND b <> 'it''s' ORDER BY {by} -- by {by}'s order")
""", """
TABLE = "users"
def rows(cur):
    cur.execute(
        f"SELECT * FROM {TABLE} "
        f"WHERE id = ? LIMIT {5}"
    )
""", """
COLUMNS: list[str]
COLUMNS = ["id", "name"] + ["age"]
def _all(cur, name, limit=10, *, order="id"):
    names = [f"u.{name}" for name in sorted(COLUMNS)]
    cur.execute(f"SELECT {', '.join(names)}, {order or 'id'} FROM users u LIMIT {limit}")
    cur.execute(f"SELECT {COLUMNS[0].lower()}, {str(limit)} FROM users WHERE {' OR '.join(['a = ?'] * 3)}")
_all(db, input(), 5, order="name")
""",
    # A list of conditions, with the values in another.
    """
def rows(cur, name, age):
    where, params = ["1 = 1"], []
    if name:
        where.append("name = ?")
        params.append(name)
    cur.execute(f"SELECT * FROM users WHERE {' AND '.join(where)}", params)
""",
    # Numbers, and a placeholder for each value.
    """
def rows(cur, ids, limit):
    marks = ", ".join(["%s"] * len(ids))
    cur.execute(f"SELECT * FROM users WHERE id IN ({marks}) LIMIT {int(limit)}", ids)
    cur.execute("SELECT * FROM users LIMIT %d" % limit)
    cur.execute(f"SELECT * FROM users LIMIT {limit:d}")
""", """
def _rows(cur, limit: int, offset: int | None = None):
    cur.execute(f"SELECT * FROM users LIMIT {limit} OFFSET {offset}")
def rows(cur, size):
    _rows(cur, max(size, 10))
""",
    # A parameter that only ever gets constants.
    """
def rows(cur):
    def count(table, column="id"):
        cur.execute(f"SELECT {column} FROM {table} WHERE a = 1")
    count("users")
    count(table="rooms", column="name")
""",
    # One place of what a function gives back.
    """
def _filters(name):
    where, params = [], []
    if name:
        where.append("name = ?")
        params.append(name)
    return " AND ".join(where) if where else "TRUE", params
def rows(cur, name):
    where, params = _filters(name)
    cur.execute(f"SELECT * FROM users WHERE {where}", params)
""",
    # Quoted values, where doubling a quote is enough.
    "import duckdb\n" + QUOTE + """
def rows(con, path, vector):
    con.execute(f"SELECT * FROM read({literal(path)}, {literal(str(vector))}) WHERE a = 1")
""", """
import sqlite3
def rows(cur, name):
    cur.execute("SELECT * FROM users WHERE name = '" + name.replace("'", "''") + "'")
""",
    # The query and a user's value in a log line.
    """
TABLE = "users"
def rows(cur, user):
    query = f"SELECT * FROM {TABLE} WHERE id = ?"
    cur.execute(query, (user,))
    log.info(f"{query} {user}")
""",
])
def test_sql_from_fixed_numeric_and_quoted_values_is_left_alone(text):
    assert flagged(text) == []


@pytest.mark.parametrize("line, text", [
    # What a caller, another file or an object gives.
    (2, 'def rows(cur, user):\n    cur.execute(f"SELECT * FROM users WHERE id = {user}")'),
    (2, 'def rows(cur, user: int):\n    cur.execute(f"SELECT * FROM users WHERE id = {user}")'),  # anyone can call it with a string
    (3, '@app.get("/users")\ndef _rows(user: int):\n    db.execute(f"SELECT * FROM users WHERE id = {user}")'),
    (3, 'from names import TABLE\ndef rows(cur):\n    cur.execute(f"SELECT * FROM {TABLE}")'),
    (3, 'class Rows:\n    def all(self, cur):\n        cur.execute(f"SELECT * FROM {self.table}")'),
    (3, 'def clear(cur, tables):\n    for table in tables:\n        cur.execute(f"DELETE FROM {table}")'),
    (2, 'def rows(cur, columns):\n    cur.execute(f"SELECT {\', \'.join(c for c in columns)} FROM users")'),
    (3, 'def rows(cur, args):\n    if (table := args["t"]):\n        cur.execute(f"DELETE FROM {table}")'),
    # A constant that isn't one, or not everywhere.
    (4, 'TABLE = "users"\ndef rows(cur, args):\n    TABLE = args["t"]\n    cur.execute(f"SELECT * FROM {TABLE}")'),
    (6, 'TABLE = "users"\ndef use(name):\n    global TABLE\n    TABLE = name\ndef rows(cur):\n    cur.execute(f"SELECT * FROM {TABLE}")'),
    (5, 'ORDERS = {"new": "id"}\ndef use(k, v):\n    ORDERS[k] = v\ndef rows(cur, k):\n    cur.execute(f"SELECT * FROM users ORDER BY {ORDERS[k]}")'),
    (3, 'ORDERS = {"new": "id"}\ndef rows(cur, k):\n    cur.execute(f"SELECT * FROM users ORDER BY {ORDERS.get(k, k)}")'),
    (4, 'def int(x):\n    return x\ndef rows(cur, user):\n    cur.execute(f"SELECT * FROM users WHERE id = {int(user)}")'),
    # A list that something else goes into, here or where it's handed on.
    (4, 'def rows(cur, extra):\n    where = ["a = 1"]\n    where.append(extra)\n    cur.execute(f"SELECT * FROM users WHERE {\' AND \'.join(where)}")'),
    (4, 'def rows(cur, extra):\n    where = ["a = 1"]\n    more(where, extra)\n    cur.execute(f"SELECT * FROM users WHERE {\' AND \'.join(where)}")'),
    # The query's fixed start, with something else added to it later.
    (3, 'T = "users"\ndef rows(cur, user):\n    query = f"SELECT * FROM {T}"\n    query += " WHERE id = " + user\n    cur.execute(query)'),
    (3, 'T = "users"\ndef rows(cur, user):\n    query = f"SELECT * FROM {T}"\n    cur.execute(query + " WHERE id = " + user)'),
    (3, 'T = "users"\ndef rows(cur, user):\n    query = f"SELECT * FROM {T}"\n    cur.execute(" ".join([query, user]))'),
    (3, 'T = "users"\ndef rows(cur, user):\n    parts = [f"SELECT * FROM {T}"]\n    parts.append(f"WHERE id = {user}")\n    cur.execute(" ".join(parts))'),
    # One fixed value beside one that isn't.
    (3, 'T = "users"\ndef rows(cur, user):\n    cur.execute("SELECT * FROM {t} WHERE id = {u}".format(t=T, u=user))'),
    (3, 'T = "users"\ndef rows(cur, user):\n    cur.execute("SELECT * FROM %s WHERE id = %s" % (T, user))'),
    (2, 'def rows(cur, name):\n    cur.execute("SELECT * FROM users WHERE name = \'%s\' LIMIT %d" % (name, 5))'),
    (2, 'T = "users"\ndef rows(c, user): c.execute(f"SELECT * FROM {T}"); c.execute(f"DELETE FROM users WHERE id = {user}")'),
    (2, 'def rows(cur, name):\n    cur.execute(f"DELETE FROM users WHERE name = {name:>10}")'),
    # The other place of what a function gives back.
    (4, 'def _filters(name):\n    return "name = ?", name\ndef rows(cur, name):\n    a, b = _filters(name); cur.execute(f"SELECT * FROM users WHERE {b}")'),
    # A parameter that gets a constant from one call and something else from another, or from who knows where.
    (2, 'def _rows(cur, where):\n    cur.execute(f"SELECT * FROM users WHERE {where}")\ndef rows(cur, args):\n    _rows(cur, "a = 1")\n    _rows(cur, args["w"])'),
    (2, 'def _rows(where):\n    db.execute(f"SELECT * FROM users WHERE {where}")\n_rows("a = 1")\nrun(_rows, request.args)'),
])
def test_sql_from_anything_else_is_still_reported(line, text):
    assert flagged(text) == [line]


@pytest.mark.parametrize("more", [
    # Under another name, or in something else.
    "(q := query)\n    cur.execute(q + user)",
    "q = query\n    q += user",
    "queries = {'a': query}\n    cur.execute(queries['a'] + user)",
    "for q in [query]:\n        cur.execute(q + user)",
    "[cur.execute(q + user) for q in [query]]",
    "match query:\n        case q:\n            cur.execute(q + user)",
    "with closing(query) as q:\n        cur.execute(q + user)",
    "q, params = query, []\n    cur.execute(q + user)",
    "cur.sql = query\n    cur.execute(cur.sql + user)",
    "def run(q=query):\n        cur.execute(q + user)",
    "run = lambda q: cur.execute(q + user)\n    run(query)",
    "(lambda q: cur.execute(q + user))(query)",
    "run = lambda: query\n    cur.execute(run() + user)",
    "more(query.strip, user)",
    "run = lambda query=query: cur.execute(query + user)",
    "q = ''\n    [cur.execute(q + user) for q in [query]]",
    "cur.sql, n = query, 1\n    cur.execute(cur.sql + user)",
    "yield query",
    # By a method, or after a function that changed it.
    "cur.execute(query.replace('users', user))",
    "cur.execute(query.format_map(user))",
    "cur.execute(Template(query).substitute(u=user))",
    "cur.execute((query or '').strip() + user)",
    "q = dedent(query)\n    q += user",
    "cur.execute(dedent(query).strip()[1:] + user)",
    "out = StringIO()\n    out.write(query)\n    out.write(user)",
    "q = Namespace(sql=query)\n    cur.execute(q.sql + user)",
    "sql = user\n    sql += dedent(query)",
    "sql = user\n    sql += query",
    "cur.execute(query % user)",
    "print(query + user, file=cur)",
    "print(query, file=cur)",
    # In a list or a dict, or by a function that isn't known to run it.
    "queries = []\n    queries.append(query)\n    cur.execute(queries[0] + user)",
    "queries = {}\n    queries.setdefault('a', query)\n    cur.execute(queries['a'] + user)",
    "for q, u in zip([query], user):\n        cur.execute(q + u)",
    "for q in filter(None, [query]):\n        cur.execute(q + user)",
    "out = StringIO(query)\n    out.seek(0, 2)\n    out.write(user)",
    "run = partial(more, user)\n    run(query)",
    "cur.execute = lambda q: cur.run(q + user)\n    cur.execute(query)",
    # By a function or a class of this file.
    "return query\ndef more(cur, user):\n    cur.execute(rows(cur, user) + user)",
    "return query, []\ndef more(cur, user):\n    q, params = rows(cur, user)\n    cur.execute(q + user)",
    "run(cur, q=query, user=user)\ndef run(cur, q, user):\n    cur.execute(q + user)",
    "cur.run(query)\nclass Cursor:\n    def run(self, q):\n        self.execute(q + self.user)",
    "run(*[cur, query, user])\ndef run(cur, q, user):\n    cur.execute(q + user)",
    "run(**{'q': query})\ndef run(q):\n    cur.execute(q + user)",
    "run(*user, query)\ndef run(q, end=''):\n    cur.execute(q + user)",
    "to_thread(run, query)\ndef run(q):\n    cur.execute(q + user)",
    "Thread(target=run, args=(query,)).start()\ndef run(q):\n    cur.execute(q + user)",
    "run(query)\ndef run(q):\n    cur.execute(q.split(';')[0] + user)",
    "run(query)\ndef run(*parts):\n    cur.execute(' '.join([*parts, user]))",
    "run(query)\n@add_user\ndef run(q):\n    cur.execute(q)",
    "cur.log(query + user)\nclass Cursor:\n    def log(self, q):\n        self.execute(q)",
    "cur.__class__.run(cur, query)\nclass Cursor:\n    def run(self, q, end=''):\n        self.execute(q + self.user)",
    "Cursor.run(cur, query)\nclass Cursor:\n    def run(self, q, end=''):\n        self.execute(q + self.user)",
    "cur.execute(query)\nclass Cursor:\n    def run(self, q):\n        self.send(q + self.user)\n    execute = run",
    "Users(query).run(user)\nclass Users(Query):\n    pass",
    "Query(query).run(user)\n@dataclass\nclass Query:\n    sql: str\n    def run(self, user):\n        db.execute(self.sql + user)",
])
def test_a_fixed_query_that_gets_something_else_later_is_reported(more):
    assert flagged(f'T = "users"\ndef rows(cur, user):\n    query = f"SELECT * FROM {{T}}"\n    {more}') == [3]


@pytest.mark.parametrize("lines", [
    "cols, params = ['id'], []\n    cols.append(user)",
    "cols = more = ['id']\n    more.append(user)",
    "more = (cols := ['id'])\n    more.append(user)",
    "*cols, last = 'id', 'name'\n    cols.append(user)",
    "(all := {'a': ['id']})['a'].append(user)\n    cols = all['a']",
    "all = (['id'], 1)\n    all[0].append(user)\n    cols = all[0]",
    "for cols in [['id'], ['name']]:\n        cols.append(user)",
    "cols = ['id']\n    def same(): return cols\n    same().append(user)",
    "def sorted(x): x.append(user)\n    cols = ['id']\n    sorted(cols)",
    "cols = {'a': 'id'}.get(*user)",
    "cols = ['id']\n    more = cols if user else []\n    more.append(user)",
    "cols = ['id']\n    more = (cols, 1)\n    more[0].append(user)",
    "cols = ['id']\n    add = cols.append\n    add(user)",
    "cols = ['id']\n    cols.insert(*user)",
    "cols = ['id']\n    [0 for cols[0] in user]",
    "cols = ['id']\n    more(same(cols), user)",
    "cols = ['id'] * 2\n    cols.append(user)",
    "cols = ['id']\n    def add(x, cols=cols): cols.append(x)\n    add(user)",
    "cols = 'id name'.split()\n    cols.append(user)",
    "cols = ['id', 'name'][:1]\n    cols.append(user)",
    "cols = {'a': 'id'}\n    cols.setdefault('b', user)",
    "cols = _cols()\ndef _cols():\n    yield user\n    return 'id'",
])
def test_a_list_that_gets_something_by_another_way_is_reported(lines):
    text = f"def rows(cur, user):\n    {lines}\n    cur.execute(f\"SELECT {{', '.join(cols)}} FROM users\")"
    assert flagged(text) == [text.count("\n") + 1]


@pytest.mark.parametrize("line, text", [
    # Names that something else can give another value.
    (4, 'T = "users"\nfrom local import *\ndef rows(cur):\n    cur.execute(f"SELECT * FROM {T}")'),
    (3, 'from local import *\ndef rows(cur, user):\n    cur.execute(f"SELECT * FROM users WHERE id = {int(user)}")'),
    (4, 'T = "users"\ndef start():\n    global q\n    q = dedent(f"SELECT * FROM {T}")\ndef more(user):\n    global q\n    q += user'),
    (4, 'T = "users"\nglobals().update(options)\ndef rows(cur):\n    cur.execute(f"SELECT * FROM {T}")'),
    (3, 'x = "id"\ndef rows(cur, columns):\n    return [(lambda: cur.execute(f"SELECT {x} FROM users"))() for x in columns]'),
    (5, 'def _cols(cols=["id"]): return cols\ndef rows(cur, user):\n    more = _cols()\n    more.append(user)\n    cur.execute(f"SELECT {\', \'.join(_cols())} FROM users")'),
    (3, 'def rows(cur, user):\n    t = "users"\n    q = f"SELECT * FROM {t}"\n    cur.execute("{q} WHERE id = {user}".format(**locals()))'),
    (4, 'T = ["users"]\nclass Rows:\n    T = [input()]\n    all = [db.execute(f"DELETE FROM {t}") for t in T]'),
    # A hint that a number is wanted, and a call with something else.
    (2, 'def _rows(cur, limit: int):\n    cur.execute(f"SELECT * FROM users LIMIT {limit}")\ndef rows(cur, args):\n    _rows(cur, args["limit"])'),
    (3, 'T = "users"\ndef rows(cur, user):\n    cur.execute(f"SELECT * FROM {T:{user}}")'),
    (3, 'from names import column\ndef rows(cur):\n    cur.execute(f"SELECT {column()} FROM users")'),
    (6, 'def column(): return "id"\ndef use(c):\n    global column\n    column = c\ndef rows(cur):\n    cur.execute(f"SELECT {column()} FROM users")'),
    (4, 'def column(): return "id"\nif input():\n    def column(): return input()\ndb.execute(f"SELECT {column()} FROM users")'),
    (5, 'def _cols(user):\n    yield user\n    return "id"\ndef rows(cur, user):\n    cur.execute(f"SELECT {\', \'.join(_cols(user))} FROM users")'),
    (3, 'a = ["id"]\ndef rows(cur, user):\n    return [cur.execute(f"SELECT {b} FROM users") for a in user for b in a]'),
    (2, 'def rows(cur, columns):\n    cur.execute(f"SELECT {columns.join()}, {columns.get()} FROM users")'),
    (4, 'T = "users"\ndef rows(cur, path):\n    with read(path) as T:\n        cur.execute(f"SELECT * FROM {T}")'),
    (5, 'T = "users"\ndef rows(cur):\n    try: run()\n    except Failed as T:\n        cur.execute(f"SELECT * FROM {T}")'),
    (5, 'T = "users"\ndef rows(cur, args):\n    match args:\n        case [T]:\n            cur.execute(f"SELECT * FROM {T}")'),
    (5, 'T = input()\nclass Rows:\n    T = "users"\n    def all(self, cur):\n        cur.execute(f"SELECT * FROM {T}")'),
    (3, 'def rows(cur, args):\n    a, b, c = *args, "id"\n    cur.execute(f"SELECT {b} FROM users")'),
    (3, 'def rows(cur, args):\n    a, b = args.split()\n    cur.execute(f"SELECT {b} FROM users")'),
    (2, 'def rows(cur, columns):\n    cur.execute(f"SELECT {columns[0]()} FROM users")'),
    (5, 'def column(c):\n    if c: return c\n    return "id"\ndef rows(cur, c):\n    cur.execute(f"SELECT {column(c)} FROM users")'),
    (4, '@wrap\ndef column(): return "id"\ndef rows(cur):\n    cur.execute(f"SELECT {column()} FROM users")'),
    (4, 'if input(): column = lambda: input()\nelse:\n    def column(): return "id"\ndb.execute(f"SELECT {column()} FROM users")'),
    # The bigger of two strings, and a number whose minus starts a comment.
    (2, 'def rows(cur, user):\n    cur.execute(f"SELECT * FROM users LIMIT {max(user, 5, key=str)}")'),
    (2, 'def rows(cur, user, limit):\n    cur.execute(f"SELECT * FROM users LIMIT {min(user, limit)}")'),
    (2, 'def rows(cur, user):\n    cur.execute(f"SELECT * FROM users LIMIT {min(user, \'9\')}")'),
    (2, 'def rows(cur, n):\n    cur.execute(f"SELECT * FROM users WHERE id = 9 -{int(n)} AND team = 1")'),
    (2, 'def rows(cur, n):\n    cur.execute("SELECT * FROM users WHERE id = 9 -%d AND team = 1" % n)'),
    (2, 'def rows(cur, n):\n    cur.execute("SELECT * FROM users WHERE id = 9 -{} AND team = 1".format(int(n)))'),
    (2, 'def rows(cur, n):\n    cur.execute("SELECT * FROM users WHERE id = 9 -{n} AND team = 1".format(n=int(n)))'),
    (2, 'def rows(cur, user):\n    cur.execute(f"SELECT {dict(enumerate(user, 1))} FROM users")'),
    # A function that gets more than its calls say.
    (2, 'def rows(cur, order):\n    cur.execute(f"SELECT * FROM users ORDER BY {order}")\nrows(cur, "id")'),
    (3, '@app.get("/")\ndef _rows(order):\n    db.execute(f"SELECT * FROM users ORDER BY {order}")\n_rows("id")'),
    (2, 'def _rows(cur, where, order="id"):\n    cur.execute(f"SELECT * FROM users ORDER BY {order}")\n_rows(cur, *args)'),
    (2, 'def _rows(cur, order="id"):\n    cur.execute(f"SELECT * FROM users ORDER BY {order}")'),
    (2, 'def _rows(cur, order="id"):\n    cur.execute(f"SELECT * FROM users ORDER BY {order}")\n_rows(cur)\nrun(_rows)'),
    (2, 'def _rows(cur, order="id"):\n    cur.execute(f"SELECT * FROM users ORDER BY {order}")\n_rows(cur)\nrun = _rows'),
    (3, 'class Rows:\n    def _all(cur, order):\n        cur.execute(f"SELECT * FROM users ORDER BY {order}")\n    first = _all(db, "id")\nRows._all(db, input())'),
    (2, 'def _rows(cur, where, order="id"):\n    cur.execute(f"SELECT * FROM users ORDER BY {order}")\n_rows(cur, **args)'),
    (2, 'def _rows(**order):\n    db.execute(f"SELECT * FROM users ORDER BY {order[\'by\']}")\n_rows(by=input(), order="id")'),
    (2, 'T = "users"\nrun = lambda T: db.execute(f"SELECT * FROM {T}")'),
    # A function that isn't the one of that name here, or that another one is put around.
    (4, 'T = "users"\ndef run(q): pass\ndef rows(run):\n    run(f"SELECT * FROM {T}")'),
    (3, 'T = "users"\n@add_user\ndef query(): return f"SELECT * FROM {T}"\ndef add_user(make): return lambda user: make() + user'),
    # A query in a class, for all who use it.
    (3, 'T = "users"\nclass Rows:\n    sql = f"SELECT * FROM {T}"\ndef rows(cur, user):\n    cur.execute(Rows.sql + user)'),
    (4, 'T = "users"\nclass Rows:\n    def __str__(self):\n        return f"SELECT * FROM {T}"\ndef rows(cur, user):\n    cur.execute(f"{Rows()} {user}")'),
    # A query inside of what gives a number, or beside a fixed one in a way of its own.
    (3, 'T = "users"\ndef rows(cur, user):\n    cur.run(f"DELETE FROM {T} WHERE id = {int(cur.one(f\'SELECT id FROM users WHERE name = {user}\'))}")'),
    (2, 'def rows(cur, user):\n    cur.run("DELETE FROM users WHERE id = %d" % cur.one(f"SELECT id FROM users WHERE name = {user}"))'),
    (3, 'T = "users"\ndef rows(cur, user):\n    cur.run(f"DELETE FROM {T}", b"DELETE FROM users WHERE id = " + user)'),
    (2, 'def rows(cur, user):\n    cur.run(b"DELETE FROM users WHERE id = %s" % user)'),
    (3, 'T = "users"\ndef rows(cur, user):\n    cur.run(f"DELETE FROM {T}", "%s" % "DELETE FROM users WHERE id = " + user)'),
    (2, 'def rows(cur, user):\n    cur.run(f"SELECT * {\' FROM users WHERE id = \' + user}")'),
    (3, 'T = "users"\ndef rows(cur, user):\n    cur.run(f"DELETE FROM {T}", str.format("DELETE FROM users WHERE id = {}", user))'),
    # A fixed end after an unknown start.
    (4, 'T = "users"\ndef rows(cur, user):\n    cur.sql = user\n    cur.sql += f" SELECT * FROM {T}"'),
])
def test_a_name_or_a_query_that_only_looks_fixed_is_reported(line, text):
    assert flagged(text) == [line]


@pytest.mark.parametrize("text", [
    'def rows(cur, user):\n    q = " UNION ".join([f"SELECT * FROM {T}"] * 2)\n    if (row := cur.execute(q).fetchone()):\n        return row + user',
    'def rows(cur, user):\n    qs = []\n    qs.append(f"SELECT * FROM {T}")\n    for q in qs:\n        cur.execute(q)\n        raise Failed(f"{q} for {user}")',
    'def rows(cur, user):\n    with cur.run(f"SELECT * FROM {T}") as rows:\n        cur.last = rows\n        return rows[0] + user',
    # The same name for another query, and the rows a query gives.
    'def rows(cur, user):\n    q = f"SELECT * FROM {T}"\n    n = cur.execute(q).fetchall()\n    log.info(f"{n} rows for {user}")\n    q = f"{user}"',
    # A query and its values from a function.
    'def _all():\n    return f"SELECT * FROM {T} WHERE id = ?", [1]\ndef rows(cur):\n    query, params = _all()\n    cur.execute(query, params)',
    'def rows(cur):\n    run(cur, f"SELECT * FROM {T}")\ndef run(cur, query):\n    cur.execute(query)\n    log.info("ran " + query)',
    'class Rows:\n    def all(self, sql, *params):\n        return self.db.fetch(sql, *params)\n    def one(self, user):\n        return self.all(f"SELECT * FROM {T}", user)[0] + user',
    'cur.execute("\\n" + "SELECT * FROM " + T)',
    'cur.execute("SELECT * FROM {table}".format(table=T))',
    'sql = "SELECT 1 UNION "\nsql += f"SELECT * FROM {T}"\ncur.execute(sql)',
    # In a circle, and through a name that the method has too.
    'query = f"SELECT * FROM {T}"\nquery = query.strip()\ndb.query(query)',
    'def rows(cur):\n    run(query=f"SELECT * FROM {T}", cur=cur)\ndef run(cur, *, query):\n    cur.execute(query)',
    'class Rows:\n    sql = f"SELECT * FROM {T} WHERE id = ?"\n    def one(self, cur, user):\n        return cur.execute(self.sql, (user,))',
    'from app.db import run_query\ndef rows():\n    return run_query(f"SELECT * FROM {T}")',
    # By what gives the text back, and into an error.
    'def rows(cur, user):\n    q = text(dedent(f"SELECT * FROM {T}").strip())\n    print(q)\n    if not cur.execute(q):\n        raise Failed(q, user)\nclass Failed(Exception): pass',
])
def test_a_fixed_query_that_goes_on_unchanged_is_left_alone(text):
    assert flagged(f'T = "users"\n{text}') == []


@pytest.mark.parametrize("driver, query", [
    # MySQL reads \\' as a quote too, so doubling isn't enough. Without a driver there's no telling.
    ("import pymysql", "SELECT * FROM users WHERE name = {literal(name)}"),
    ("import sqlite3, pymysql", "SELECT * FROM users WHERE name = {literal(name)}"),
    ("", "SELECT * FROM users WHERE name = {literal(name)}"),
    # In Postgres, the backslashes of an E'...' count.
    ("import psycopg", "SELECT * FROM users WHERE name = E{literal(name)[1:]}"),
    # Inside other quotes, or cut, a quoted value ends the string it's in.
    ("import sqlite3", "SELECT * FROM users WHERE name = '{literal(name)}'"),
    ("import sqlite3", "SELECT * FROM users WHERE name = {literal(name)[:20]}"),
    ("import sqlite3", "SELECT * FROM users WHERE name = {literal(name):.20}"),
    ("import sqlite3", "SELECT * FROM users WHERE name = {literal(name)!r}"),
    ("import sqlite3", """SELECT * FROM users WHERE name = '{name.replace("'", "''")!r}'"""),
    ("import sqlite3", """SELECT * FROM "users '{name.replace("'", "''")}'" WHERE id = 1"""),
    ("import sqlite3", 'SELECT * FROM "users {literal(name)}" WHERE id = 1'),
    ("import psycopg; E = 'E'", """SELECT * FROM users WHERE name = {E}'{name.replace("'", "''")}'"""),
    ("import psycopg; q = 'E'; q += literal(input())", "SELECT * FROM users WHERE name = {q}"),
    ("import sqlite3; C = '1 --'", "SELECT * FROM users WHERE id = {C} AND name = {literal(name)}"),
    ("import sqlite3", 'SELECT * FROM users WHERE name = {name.replace(chr(39), "")}'),
    ("import sqlite3", """SELECT * FROM users WHERE name = '{name.replace("'", "''", count=1)}'"""),
    ("import sqlite3", """SELECT * FROM users WHERE name = '{escape("'", "''")}'"""),
    ("import sqlite3", "SELECT * FROM users WHERE name IN {(literal(name), 1)}"),
    ("import sqlite3", '''SELECT * FROM users WHERE name = {"'" + name.replace("'", "''") + "''"} OR name = {literal(name)}'''),
    ("import sqlite3; Q = \"'\"", "SELECT * FROM users WHERE name = {Q} {literal(name)} {Q}"),
    ("import sqlite3", """SELECT * FROM users WHERE name IN ({"','".join([literal(name)])})"""),
    # After what makes the quotes count for something else.
    ("import psycopg", "SELECT * FROM users WHERE name = E{literal(name)}"),
    ("import psycopg", "SELECT * FROM users WHERE name IN ({', E'.join(literal(n) for n in name)})"),
    ("import psycopg", "SELECT * FROM users WHERE name = $$ {literal(name)} $$"),
    ("import psycopg", "SELECT * FROM users WHERE name = E'a' {literal(name)}"),
    ("import sqlite3", "SELECT * FROM users /* don't */ WHERE name = '{literal(name)}'"),
    ("import sqlite3", "SELECT * FROM users WHERE id = 1-{int(id)} AND name = {literal(name)}"),
    # The driver puts its own quotes there.
    ("import psycopg2", "SELECT * FROM users WHERE name = {literal(name)} AND team = %(team)s"),
    # The file can send its SQL to another database.
    ("import sqlite3, clickhouse_connect", "SELECT * FROM users WHERE name = {literal(name)}"),
    ("import sqlite3, sqlalchemy", "SELECT * FROM users WHERE name = {literal(name)}"),
    ("import psycopg2; URL = 'redshift://db'", "SELECT * FROM users WHERE name = {literal(name)}"),
    ("import duckdb; from app import spark", "SELECT * FROM users WHERE name = {literal(name)}"),
])
def test_a_quoted_value_counts_only_whole_and_where_doubling_is_enough(driver, query):
    text = f"{driver or 'import os'}\n{QUOTE.strip()}\ndef rows(cur, name):\n    cur.execute(f\"\"\"{query}\"\"\")"
    assert flagged(text) == [5]


@pytest.mark.parametrize("query, lines", [
    ("SELECT {', '.join(name(c) for c in columns)} FROM {name(table)}", []),
    ("SELECT * FROM {name(table)} WHERE {' AND '.join([f'{name(c)} = ?' for c in columns])}", []),
    ("SELECT * FROM {quoted}", []),
    ("SELECT * FROM {'{}.users LIMIT {}'.format(name(table), int(limit))}", []),
    ("SELECT {'id' if limit else 'age'}, {', '.join(('id', 'age'))} FROM {name(table)}", []),
    ("""SELECT * FROM users WHERE name LIKE '{table.replace("'", "''")}%' LIMIT 5""", []),
    # In other quotes or a comment, or without its own.
    ("SELECT * FROM '{name(table)}'", [5]),
    ('SELECT * FROM "{name(table)}"', [5]),
    ("SELECT * FROM {name(table)[1:]}", [5]),
    ("SELECT * FROM {name(table).strip(limit)}", [5]),
    ("""SELECT {"'".join(name(c) for c in columns)} FROM users""", [5]),
    ("SELECT {'--'.join(name(c) for c in columns)} FROM users", [5]),
    ("""SELECT {", ".join(name(c) + "'" for c in columns)} FROM users""", [5]),
    # Another quote is doubled, or none is.
    ("""SELECT * FROM {"'{}'".format(table.replace('"', '""'))}""", [5]),
    ("""SELECT * FROM {'"{}"'.format(table)}""", [5]),
    # Something else beside it.
    ("SELECT {', '.join(name(c) if c else c for c in columns)} FROM users", [5]),
    ("SELECT {limit.join(name(c) for c in columns)} FROM users", [5]),
    ("SELECT * FROM {'{} LIMIT {}'.format(name(table), limit)}", [5]),
    ("SELECT * FROM {'{} LIMIT {n}'.format(name(table), n=limit)}", [5]),
    ("""SELECT {'{} "{}" {}'.format(*("id", "age"), table.replace('"', '""'), 1)} FROM users""", [5]),
])
def test_a_name_with_its_quotes_doubled_counts_as_a_quoted_value_does(query, lines):
    text = """\
from app.db import sqlite3
def name(value): return '"{}"'.format(value.replace('"', '""'))
def rows(cur, table, columns, limit):
    quoted = name(table)
"""
    assert flagged(f"{text}    cur.execute(f'''{query}''')") == lines


def test_doubled_quotes_without_quotes_around_them_change_nothing():
    text = "import sqlite3\ndef rows(cur, n):\n    n = n.replace(\"'\", \"''\")\n    cur.execute(f\"SELECT * FROM users WHERE id = {n}\")"
    assert flagged(text) == [4]


EDIT = """\
diff --git a/app/db.py b/app/db.py
--- a/app/db.py
+++ b/app/db.py
@@ -9,1 +9,2 @@ def rows(cur):
     pass
+    cur.execute(f"SELECT * FROM {TABLE}")
"""


def test_the_files_full_text_says_where_a_value_comes_from():
    files = parse_diff(EDIT)
    body = "\n" * 7 + 'def rows(cur):\n    pass\n    cur.execute(f"SELECT * FROM {TABLE}")\n'
    found = [[f.line_start for f in patterns.check(files, contents)] for contents in (
        None, {"app/db.py": 'TABLE = "users"' + body}, {"app/db.py": "TABLE = input()" + body},
        {"app/db.py": 'TABLE = "users"\n' + body},  # a push behind the diff: this line is another one there
        {"app/db.py": 'TABLE = "users"' + body + "def ("},  # doesn't parse
    )]
    assert found == [[10], [], [10], [10], [10]]


def test_a_review_reads_the_full_text_of_a_changed_file_that_builds_sql():
    policy = Policy(checks=Checks(bandit=False))
    edited, new = parse_diff(EDIT), new_file('cur.execute(f"SELECT * FROM {TABLE}")')
    plain = parse_diff(EDIT.replace("{TABLE}", "users"))
    test = parse_diff(EDIT.replace("app/db.py", "tests/test_db.py"))
    assert to_read(policy, edited)[0] == edited
    assert [to_read(policy, files)[0] for files in (new, plain, test)] == [[], [], []]  # a new file's diff has all of it
    # Many of them don't push out a file that another check reads.
    many = [parse_diff(EDIT.replace("app/db.py", f"app/db{n}.py"))[0] for n in range(30)]
    awaited = parse_diff(EDIT.replace("app/db.py", "app/later.py").replace("cur.execute", "await cur.execute").replace("{TABLE}", "users"))
    assert to_read(policy, many + awaited)[0] == awaited + many[:20]


def test_a_long_query_takes_no_long_time_and_no_error():
    parts = " + ".join(["TABLE"] * 3000)
    assert flagged(f'TABLE = "a"\nquery = "SELECT * FROM " + {parts}') in ([], [2])
    names = "\n".join(f'q{n + 1} = f"SELECT * FROM {{q{n}}} a, {{q{n}}} b"' for n in range(300))
    assert flagged(f'q0 = "a"\n{names}') in ([], list(range(2, 302)))


@pytest.mark.parametrize("line, times", [
    ('q = f"SELECT * FROM {T}"', 4_000),
    ('def run(q): db.execute(q)\nrun(f"SELECT * FROM {T}")', 3_000),
    ("q = 'SELECT * FROM ' + " + " + ".join(["T"] * 900), 40),
    ("\n".join(["str('DELETE FROM a' + str("] * 60) + "T" + "))" * 60, 110),
    ('def run(*q, ' + ", ".join(f"a{n}=0" for n in range(9_000)) + '): pass' + '\nrun(*[f"SELECT * FROM {T}"])' * 3_000, 1),
])
def test_a_file_full_of_queries_takes_no_long_time(line, times):
    started = time.process_time()
    flagged("T = 'users'\n" + f"{line}\n" * times)
    assert time.process_time() - started < 4


# ── PHP ──────────────────────────────────────────────────────────────────

IN = "$in = implode(',', array_fill(0, count($ids), '?'));\n"
DELETE = '$db->run("DELETE FROM users WHERE id IN ($in)", $ids);'


def php(text):
    """The lines flagged in a PHP file, counted from the one after `<?php`."""
    return [line - 1 for line in flagged("<?php\n" + text, "src/Users.php")]


@pytest.mark.parametrize("text", [
    IN + DELETE,
    IN + DELETE.replace("$in", "{$in}"),
    "$in = str_repeat('?,', count($ids) - 1) . '?';\n" + DELETE,
    "$in = rtrim(str_repeat('?,', count($ids)), ',');\n" + DELETE,
    # Conditions, with the values in another variable.
    "$where = 'a = ?';\nif ($b) { $where .= ' AND b = ?'; }\n$db->run(\"SELECT * FROM users WHERE $where\", $values);",
    ("$more = $ids === [] ? '' : ' AND id IN (' . implode(',', array_fill(0, count($ids), '?')) . ')';\n"
    '$db->run("SELECT * FROM users WHERE a = ?$more", $values);'),
    IN + '$sql = "SELECT * FROM users WHERE id IN ($in)";\n$sql .= " AND b = ?";\n$db->run($sql);',
    # Numbers, which PHP makes sure of.
    '$limit = (int) $_GET["limit"];\n$db->run("SELECT * FROM users LIMIT $limit");',
    'function rows(int $limit) { $db->run("SELECT * FROM users LIMIT $limit"); }',
    # A constant, and a name that means something else in the next function.
    ("class A {\nconst LIVE = 'gone = 0';\nfunction a() { $live = 'a = ? AND ' . self::LIVE;\n$db->run(\"SELECT * FROM users WHERE $live\"); }\n"
    "function b($live) { return $live; } }"),
    # A private function that only gets the same row of `?`.
    "class A {\nfunction a($ids) { " + IN + "$out['b'] = $this->b($ids, $in); }\nprivate function b(array $ids, string $in) { " + DELETE + " } }",
    # Quotes and brackets in comments, in HTML and in the code of a string.
    "/* it's { */ // don't (\n#[A('}')]\nfunction a($ids) { require_once 'db.php';\n" + IN + "echo \"{$b['}']}\"; ?> it's { <?php " + DELETE + " }",
    ('function rows(?int $limit, int|null $skip) { $dir = $_GET["d"] === "up" ? "ASC" : "DESC"; $from = ((int) $skip - 1) * 20;\n'
    '$db->run("SELECT * FROM users ORDER BY id $dir LIMIT $limit OFFSET $from"); }'),
    # What's done with a query that has nothing else in it.
    "function rows($ids) { " + IN + 'return ["SELECT * FROM users WHERE id IN ($in)", $ids]; }',
    "function rows($ids) { " + IN + 'if (!$rows = $db->prepare("SELECT * FROM users WHERE id IN ($in)")) { return array(); }\n'
    '$rows->execute($ids);\nforeach ($rows as $row) { echo $row["name"] . $x; } }',
    IN + '$db->query($db->prepare("DELETE FROM users WHERE id IN ($in)", ...$ids));',
    IN + '$rows = mysqli_prepare($db, "SELECT * FROM users WHERE id IN ($in)") or die("no rows: " . mysqli_error($db));\nmysqli_stmt_execute($rows);',
    IN + '$sql = "SELECT * FROM users WHERE id IN ($in)";\nif (!$db->prepare($sql)->execute($ids)) { throw new DbError("$sql: " . $db->error); }',
    "class A {\nprivate function sql($ids) { " + IN + 'return "SELECT * FROM users WHERE id IN ($in)"; }\n'
    "function rows($ids) { $sql = $this->sql($ids) . ' LIMIT 1';\nreturn $this->fetch($sql, $ids); }\n"
    "private function fetch($sql, $values) { return $this->db->prepare($sql)->execute($values); } }",
    "function rows($ids) { " + IN + 'return $this->cached(fn() => $this->db->fetchAll("SELECT * FROM users WHERE id IN ($in)", $ids)); }',
    IN + '$this->run("SELECT * FROM users WHERE id IN ($in)", ...$ids);\nfunction &run($sql, ...$values) { return $db->execute($sql, $values); }',
    "class A {\nprivate function sql($ids) { " + IN + 'return ["SELECT * FROM users WHERE id IN ($in)", $ids]; }\n'
    "function rows($ids) { [$sql, $values] = $this->sql($ids);\n$sql .= ' LIMIT 1'; return $this->db->fetchAll($sql, $values); } }",
    # Conditions kept in an array.
    "function rows($name, $tags) { $where = ['deleted = 0']; $values = [];\n"
    "if ($name) { $where[] = 'name = ?'; $values[] = $name; }\n"
    "foreach ($tags as $tag) { array_push($where, 'tag = ?', \"seen = 1\"); $values[] = $tag; }\n"
    "$where = array_merge($where, array('x' => 'a = 1'));\n$in = implode(' AND ', $where);\n" + DELETE + " }",
    "class A { const NAMES = ['a', 'b'];\nfunction rows() { $in = '';\nforeach (self::NAMES as $i => $name) { $in .= \" AND $name = ?\"; }\n" + DELETE + " } }",
    # What `array_map` and `sprintf` give, whatever goes in.
    "$in = implode(',', array_map('intval', $_GET['ids']));\n" + DELETE,
    "$in = implode(',', array_map(fn($id) => '?', $ids)) . implode(',', array_map(static function ($id) { return '(?, ?)'; }, $rows));\n" + DELETE,
    "$in = sprintf('%d, %05.1f, 100%%', $_GET['a'], $b) . sprintf(\"%s = '%s'\", 'a', $c ? 'b' : 'c');\n" + DELETE,
    # What a function of this file gives.
    "function rows($ids) { return implode(',', array_fill(0, count($ids), '?')); }\n$in = rows($_GET['ids']);\n" + DELETE,
    "class A {\nfunction rows($name) { [$in, $values] = $this->where($name); list(, $order) = self::order(); $in .= $this->more() . $order;\n" + DELETE + " }\n"
    "private function where($name) { $where = []; if (!$name) { return ['1', []]; }\n$where[] = 'name = ?'; return [implode(' AND ', $where), [$name]]; }\n"
    "private function more() { if ($this->all) { return; } return ' LIMIT 1'; }\npublic static function order() { return array(1, 'ORDER BY id'); } }",
    # WordPress's table names and lists of numbers.
    ("function rows($name) { global $wpdb; $more = $wpdb->prefix . 'more'; $all[] = $wpdb->prepare('name = %s', $name);\n$all = implode(' OR ', $all);\n"
    '$wpdb->query("DELETE FROM $wpdb->posts WHERE $all"); }'),
    "$all = $wpdb->prepare('name = %s', $name);\n$wpdb->query(\"DELETE FROM $wpdb->posts WHERE type = 'page' AND ($all) AND a = 'b'\");",
    ("$in = implode(',', wp_parse_id_list($_GET['in']));\n$blog = $wpdb->get_blog_prefix($id) . 'posts'; $day = gmdate('Y-m-d');\n"
    "$wpdb->query(\"DELETE FROM {$blog} WHERE id IN ($in) AND day < '$day'\");"),
    "function rows($text) { parse_str($text, $values); " + IN + DELETE + " }",
    # A database class's own short names for running a query.
    *(IN + f'foreach ((array) $this->db->{method}("SELECT * FROM users WHERE id IN ($in)", [...$ids]) as $row) {{ $names[] = $row["name"]; }}'
      for method in ("all", "one", "val", "row", "col", "cell", "column", "first", "single")),
    'function rows(int $limit) { $limit = max(1, min(500, $limit));\n$db->run("SELECT * FROM users LIMIT $limit"); }',
    # A private function with the name of an array's key.
    "class A {\nfunction a($ids) { $out = ['a' => 0, 'b' => 0]; " + IN + "$out['b'] = $this->b($ids, $in); }\nprivate function b($ids, $in) { " + DELETE + " } }",
])
def test_php_sql_with_rows_of_placeholders_and_fixed_text_is_left_alone(text):
    assert php(text) == []


@pytest.mark.parametrize("line, text", [
    (1, '$db->run("SELECT * FROM users WHERE id = $id");'),
    (2, '$id = $_GET["id"];\n$db->run("SELECT * FROM users WHERE id = $id");'),
    (1, 'function row(string $id) { $db->run("SELECT * FROM users WHERE id = $id"); }'),
    (1, 'function row(int|string $id) { $db->run("SELECT * FROM users WHERE id = $id"); }'),
    (1, "function rows($a = [1, (2)], string $column = 'id') { $db->run(\"SELECT * FROM users WHERE $column = 1\"); }"),
    (1, "$f = fn(string $column = 'id') => $db->run(\"SELECT * FROM users WHERE $column = 1\");"),
    (2, "$in = implode(',', $ids);\n" + DELETE),
    (2, "$in = implode(',', array_fill(0, 3, $id));\n" + DELETE),
    (2, IN + '$db->run("DELETE FROM users WHERE id IN ($in) AND name = \'$name\'", $ids);'),
    (2, IN + '$db->run("DELETE FROM users WHERE id IN ($in) AND $row[name]", $ids);'),
    (2, IN + '$db->run("DELETE FROM users WHERE id IN ($in) AND {$this->name}", $ids);'),
    (2, IN + '$db->run("DELETE FROM users WHERE id IN ($in) AND name = " . $name);'),
    # Another value for the same name.
    (3, IN + "$in = $_GET['in'];\n" + DELETE),
    (3, IN + "$in .= $_GET['in'];\n" + DELETE),
    (3, IN + "$in ??= $_GET['in'];\n" + DELETE),
    (3, IN + "[$in, $x] = rows();\n" + DELETE),
    (3, IN + "foreach ($rows as $k => $in) {\n" + DELETE + " }"),
    (4, IN + "$other = &$in;\n$other = $_GET['in'];\n" + DELETE),
    (3, IN + "extract($_GET);\n" + DELETE),
    (4, "class A { function a($ids) { " + IN + "}\nfunction b($ids) { $in = $_GET['in'];\n" + DELETE + " } }"),
    (3, "$in = $a ? '?' : $b;\n\n" + DELETE),
    # More put after the query later.
    (2, IN + '$sql = "SELECT * FROM users WHERE id IN ($in)";\n$sql .= " AND name = $name";\n$db->run($sql);'),
    (2, IN + '$sql = "SELECT * FROM users WHERE id IN ($in)";\n$db->run($sql . $name);'),
    # A function that others can call, or that gets something else once.
    (3, "class A { function a($ids) { " + IN + "$this->b($ids, $in); }\npublic function b($ids, string $in) { " + DELETE + " } }"),
    (3, "class A { function a($ids) { " + IN + "$this->b($ids, $in); $this->b($ids, $x); }\nprivate function b($ids, string $in) { " + DELETE + " } }"),
    (3, "class A { function a($ids) { " + IN + "$this->b($ids, $in); map([$this, 'b'], $x); }\nprivate function b($ids, string $in) { " + DELETE + " } }"),
    # Text that only looks like the name's value.
    (2, "// $in = '?';\n" + DELETE),
    (2, "/* $in = '?'; */ $s = '$in = 1;'; ?> $in = 1; <?php\n" + DELETE),
    (3, IN + "$in /* row */ = $_GET['in'];\n" + DELETE),
    (3, "$in = '?' // row;\n. $_GET['in'];\n" + DELETE),
    (3, IN + 'echo "{$a[$in = $_GET[\'in\']]}";\n' + DELETE),
    (2, "/*\n * it's */ $db->run(\"DELETE FROM users WHERE id = $id\");"),
    # Something else that writes to the name.
    (3, IN + "['in' => $in] = $_GET;\n" + DELETE),
    (3, IN + "if ($a) [$b, [$in]] = $_GET['in'];\n" + DELETE),
    (3, "function fill(&$a) { $a = $_GET['in']; }\n" + IN.strip() + " fill($in);\n" + DELETE),
    (3, IN + "Filters::add($in, $_GET['in']);\n" + DELETE),
    (3, IN + "PREG_MATCH('/;/', $_GET['in'], $in);\n" + DELETE),
    (3, IN + "Extract($_GET);\n" + DELETE),
    (3, IN + "include 'filters.php';\n" + DELETE),
    (4, "function rows($a) { include 'filters.php';\nif ($a) { $in = '?'; }\n\n" + DELETE + " }"),
    (3, IN + "$GLOBALS['in'] = $_GET['in'];\n" + DELETE),
    (2, "$in = isset($in) ? $in : '?';  // from the file that includes this one\n" + DELETE),
    # A prepared value that loses a quote, or that's put between two.
    *((2, f"$in = $db->prepare('%s', $_GET['in']); $all = [$in]; $users = 'users'; $sql = \"SELECT * FROM users WHERE name = '\";\n$db->run({sql});") for sql in [
        """"SELECT * FROM users WHERE name = '$in'\"""", """"SELECT * FROM users WHERE name = \\"$in\\"\"""", """"SELECT * FROM $users WHERE name = '" . $in . "'\"""",
        """"SELECT * FROM users WHERE id = $in OR name = '$in'\"""", """"SELECT * FROM $users WHERE name IN (" . implode("','", $all) . ")\"""",
        """$sql . $in . "' OR id IN (SELECT id FROM $users)\"""", """"SELECT * FROM $users WHERE name = " . sprintf("'%s'", $in)"""]),
    (3, "$in = $db->prepare('%s', $_GET['in']);\n$in = substr($in, 0, 9);\n" + DELETE),
    (2, IN + '$this->run($db->prepare("SELECT * FROM users WHERE id IN ($in) AND name = %s", $name));\nfunction run($sql) { $this->db->query(substr($sql, 0, 99)); }'),
    *((3, f"function rows($name) {{ {IN}{more};\n{DELETE} }}\nclass Db {{ function prepare($a, $b) {{ return $a . $b; }} }}") for more in [
        "$$name = $_GET['in']", "eval($name)", "global $in", "static $in", "$in{0} = $name", "foreach ($_GET['in'] as $in) { }", "try { } catch (E $in) { }",
        "$in = $_GET['in'] ?? $a == $b", "$in = implode(...$_GET['in'])", "$in = $name . $more = '?'", "$in = $more .= $name", "$in = '?' | $name", "$in = '?' . (yield $name + 1)",
        "$_GET['a'] = '?'; $in = $_GET['in']", "$in = $other->count($name)", "$in = $other::$name", "$other->rows($in)", "fill(name: $in)", "fill(...$in)",
        "fill(($in))", "foreach (($in) as &$one) { }", "$this->prepareWhere($in)", "parent::fetchFilters($in)", "$in = prepare('?', $name)", "$in = $other->prepare('?', $name)"]),
    (3, IN + "$other->query($in);\n" + DELETE + " class B { function query(&$a) { $a = $_GET['in']; } }"),
    (2, "goto a; $in = '?'; a:\n" + DELETE),
    # A word that's a name here.
    *((2, f"class A {{ function {head} {{ if ($ids) {{ $in = '?'; }} $in = $_GET['in'];\n{DELETE} }} }}") for head in ["class($ids)", "&class($ids)", "rows($ids): Enum"]),
    (2, "function rows($ids) { $in = '?'; switch ($ids) { case Enum::A: { $in = $_GET['in']; } }\n" + DELETE + " }"),
    (2, "if ($a) $in = '?';\n" + DELETE),
    (2, "$in .= '?';\n" + DELETE),
    *((2, f"function rows($ids) {{ {IN}each({call}; }}") for call in [
        "function ($in) { " + DELETE + " })", f"fn($in) => {DELETE.rstrip(';')})", "class: 'A', call: function ($a) { $in = $a; if ($a) { $in = '?'; " + DELETE + " } })"]),
    # A type or a function that isn't the one it looks like.
    (1, 'function row(string | int $id) { $db->run("SELECT * FROM users WHERE id = $id"); }'),
    (2, "use function A\\count; $in = count($_GET['in']);\n" + DELETE),
    (2, "use function A\\{count}; $in = count($_GET['in']);\n" + DELETE),
    (2, "use function A\\size as count; $in = count($_GET['in']);\n" + DELETE),
    (2, "function count($a) { return $a; } $in = count($_GET['in']);\n" + DELETE),
    (2, "$in = implode(',', array_fill(0, f(1, '?'), $id, '?'));\n" + DELETE),
    # A value that isn't fixed, in an array.
    *((3, f"function row($ids) {{ $all = ['?'];\n{more}; $in = implode(',', $all);\n{DELETE} }}") for more in [
        "[&$one] = $all; $one = $_GET['in']",
        "$all[] = $_GET['in']", "$all = ['?', ...$_GET['in']]", "array_push($all, '?', $_GET['in'])", "array_unshift($all, $_GET['in'])",
        "$all = array_merge($all, $_GET['in'])", "$all += $_GET['in']", "$all = $all + $_GET['in']", "array_push($all, ...$_GET['in'])", "$all = array_keys([$_GET['in'] => '?'])", "foreach ($all as &$one) { $one = $_GET['in']; }",
        "foreach ([$_GET['in'] => '?'] as $key => $one) { $all[] = $key; }", "foreach ($_GET['in'] as $one) { $all[] = $one; }",
        "foreach ($db->prepare('SELECT a FROM b') as $one) { $all[] = $one; }"]),
    # What `array_map` and `sprintf` pass on.
    *((2, f"$in = {value};\n{DELETE}") for value in [
        "implode(',', array_map('trim', $_GET['in']))", "implode(',', array_map(fn($id) => \"'$id'\", $_GET['in']))",
        "implode(',', array_map(function ($id) { if ($id) { return $id; } return '?'; }, $_GET['in']))", "sprintf('%d, %s', 1, $_GET['in'])",
        "sprintf('%c', $_GET['in'])", "sprintf(\"\\x25s\", $_GET['in'])", "sprintf($_GET['in'], 1)", "sprintf(\"%'.9s\", $_GET['in'])"]),
    (3, "$in = sprintf('id = %d AND name = %%1$s', $id);\n$db->run($db->prepare(\n\"SELECT * FROM users WHERE $in\", $_GET['in']));"),
    # A function that gives something else, or that another class can have its own of.
    *((2, f"class A {{ function row($ids) {{ {call};\n{DELETE} }}\n{function} }}") for call, function in [
        ("$in = $this->a($_GET['in'])", "private function a($in) { if (!$in) { return '?'; } return $in; }"),
        ("$in = $this->a()", "function a() { return '?'; }"), ("$in = $other->a()", "private function a() { return '?'; }"),
        ("$in = static::a()", "private static function a() { return '?'; }"), ("$in = $this->a()", "use B; private function a() { return '?'; }"),
        ("$in = a()", "private function a() { return '?'; }"),
        ("$in = ''; foreach ($this->a($_GET['in']) as $one) { $in .= $one; }", "private function a($in) { yield $in; return ['?']; }"),
        ("$in = ''; foreach ($this->a($_GET['in']) as $one) { $in .= $one; }", "private function a($in) { yield '?' => $in; }"),
        ("$in = $this->a()", "function b() { return new class { private function a() { return '?'; } }; }"),
        ("[$a, $in] = $this->a($_GET['in'])", "private function a($in) { return ['?', $in]; }"),
        ("[$a, $in] = $this->a($_GET['in'])", "private function a($in) { return $in; }"),
        ("[$in] = $this->a($_GET['in'])", "private function a($in) { return [1 => '?', 0 => $in]; }"),
        ("[$a, $in] = $this->a($_GET['in'])", "private function a($in) { return [...$in, '?', '?']; }"),
        ("[$in, $b] = $this->a[$_GET['in']]", "private function a() { return ['?', '?']; }"),
        ("['b' => $in] = $this->a($_GET['in'])", "private function a($in) { return ['?', $in]; }"),
        ("[$a, [$in]] = $this->a($_GET['in'])", "private function a($in) { return ['?', [$in]]; }")]),
    (2, "if ($old) { function a() { return '?'; } } $in = a();\n" + DELETE),
    (2, "$in = self::a();\n" + DELETE),
    (2, "use function B\\a; function a() { return '?'; } $in = a();\n" + DELETE),
    # What else WordPress's database object holds, and what's put next to a table's name.
    *((2, f"function rows($name) {{ global $wpdb;\n$wpdb->query({sql}); }}") for sql in [
        '"DELETE FROM $wpdb->posts WHERE name = \'$name\'"', '"DELETE FROM $wpdb->posts WHERE name = " . $name', '"SELECT a FROM b WHERE c = \'$wpdb->last_query\'"',
        '"DELETE FROM $other->posts"', '"DELETE FROM {$wpdb->posts->name}"', '$wpdb->prepare("DELETE FROM $wpdb->posts WHERE name = %1\\$s", $name)',
        '$wpdb->prepare("DELETE FROM $wpdb->posts WHERE name = %\'x9s", $name)']),
    *((2, more + '\n$wpdb->query("DELETE FROM {$wpdb->posts} WHERE a = 1");') for more in [
        "$wpdb->posts = $_GET['in'];", "$wpdb->posts['a'] = $_GET['in'];", "[$wpdb->posts] = $_GET['in'];", "$in = &$wpdb->posts; $in = $_GET['in'];", "foreach ($_GET['in'] as $wpdb->posts)"]),
    *((3, f"function rows($text) {{ {IN}{call};\n{DELETE} }}") for call in ["parse_str($text)", "parse_str($text, $in)"]),
    # More put together with the query where it's written.
    (2, IN + '$db->run($name . /* and */ "SELECT * FROM users WHERE id IN ($in)");'),
    (2, IN + '$db->run(("SELECT * FROM users WHERE id IN ($in)") . $name);'),
    (2, IN + '$db->run(sprintf("SELECT * FROM users WHERE id IN ($in) AND name = \'%s\'", $name));'),
    (2, IN + '$db->run(implode(" ", ["SELECT * FROM users WHERE id IN ($in)", "AND name = \'$name\'"]));'),
    (2, IN + '$db->run($db->prepare("SELECT * FROM users WHERE id IN ($in)", $ids) . " AND name = \'$name\'");'),
    (2, IN + '$db->run($db->prepare("SELECT * FROM users WHERE id IN ($in) AND name = %1\\$s", $name));'),
    # And later, by the name that it's given.
    (2, IN + '$sql = "SELECT * FROM users WHERE id IN ($in)";\n$db->run("$sql AND name = \'$name\'");'),
    (2, IN + '$sql = "SELECT * FROM users WHERE id IN ($in)";\n$db->run(sprintf($sql, $name));'),
    (2, IN + '$sql = "SELECT * FROM users WHERE id IN ($in)";\n$all = $sql; $all .= $name;\n$db->run($all);'),
    (2, IN + '$this->sql = "SELECT * FROM users WHERE id IN ($in)";\n$this->sql .= $name;'),
    (2, IN + '$parts[] = "SELECT * FROM users WHERE id IN ($in)";\n$parts[] = $name;\n$db->run(implode(" ", $parts));'),
    (2, IN + '$sql = $db->prepare("SELECT * FROM users WHERE id IN ($in)", $ids);\n$sql .= $name;'),
    (2, IN + '$parts = ["SELECT * FROM users WHERE id IN ($in)", $name];\n$db->run(implode(" ", $parts));'),
    *((2, f'function rows($ids, $name) {{ {IN}$sql = {sql};\n$db->run({more} . $name); }}') for sql, more in [
        ('function &() use ($in) { if ($in) { return "SELECT * FROM users WHERE id IN ($in)"; } }', "$sql()"), ('fn() => "SELECT * FROM users WHERE id IN ($in)"', "$sql()"),
        ('"SELECT * FROM users WHERE id IN ($in)"', "compact('sql')['sql']"), ('"SELECT * FROM users WHERE id IN ($in)"', "get_defined_vars()['sql']"),
        ('new Query("SELECT * FROM users WHERE id IN ($in)")', "$sql->sql")]),
    # And in another function of the file.
    *((2, f'function sql($ids) {{ {IN}{gives}; }}\n{takes}') for gives, takes in [
        ('yield "SELECT * FROM users WHERE id IN ($in)"', "foreach (sql($ids) as $sql) { $db->run($sql . $name); }"),
        ('yield 1 => "SELECT * FROM users WHERE id IN ($in)"', "foreach (sql($ids) as $sql) { $db->run($sql . $name); }"),
        ('return "SELECT * FROM users WHERE id IN ($in)"', "$db->run(call_user_func('sql', $ids) . $name);"),
        ('return "SELECT * FROM users WHERE id IN ($in)"', "$db->run($this->{'s' . 'ql'}($ids) . $name);"),
        ('return ["SELECT * FROM users WHERE id IN ($in)"][0] . $_GET["name"]', ""),
        ('return ["SELECT * FROM users WHERE id IN ($in)", $ids]', "[$sql, $values] = sql($ids); $db->run($sql . $name);"),
        ('return ["SELECT * FROM users WHERE id IN ($in)", 1]', "[$sql, $one] = sql($ids); $db->run($sql . $name);"),
        ('return ["SELECT * FROM users WHERE id IN ($in)", 1]', "$db->run(sql($ids)[0] . $name);")]),
    *((2, IN + f'$this->run("SELECT * FROM users WHERE id IN ($in)", $name);\nfunction run({takes}); }}') for takes in [
        "...$all) { $this->db->query($all[0] . $all[1]", "$sql) { $this->db->query(implode(func_get_args())", ") { $this->db->query(func_get_arg(0) . func_get_arg(1)"]),
    (2, IN + '$this->run("SELECT * FROM users WHERE id IN ($in)", $name);\nfunction run($sql, $name) { $this->db->query($sql . $name); }'),
    (2, "function sql($ids) { " + IN + 'return "SELECT * FROM users WHERE id IN ($in)"; }\n$db->run(sql($ids) . $name);'),
    (2, IN + 'later("SELECT * FROM users WHERE id IN ($in)", $name);\nfunction later($sql, $name) { $db->query($sql . $name); }'),
    (2, IN + '$all = array_filter(["SELECT * FROM users WHERE id IN ($in)"], fn($sql) => $db->query($sql . $name));'),
    (2, IN + 'array_map(function ($sql) use ($name) { $db->query($sql . $name); return 1; }, ["SELECT * FROM users WHERE id IN ($in)"]);'),
    (2, IN + '$all = [$db->prepare("SELECT * FROM users WHERE id IN ($in)")];\nforeach ($all as $sql) { $db->query($sql . $name); }'),
    (2, IN + '$this->run("SELECT * FROM users WHERE id IN ($in)", $name);\nfunction run($sql, $name) { $sql .= $name; $this->db->query($sql); }'),
    (2, "class A {\nprivate function __construct($in) { " + DELETE + " }\nfunction a() { $this->__construct('?'); return new self($_GET['in']); } }"),
    (2, "class A { function a() { $this->row(1, '?', $_GET['in']); }\nprivate function row($ids, ...$in) { " + DELETE + " } }"),
    (2, IN + '$this->run(values: $ids, sql: "SELECT * FROM users WHERE id IN ($in)");\nfunction run($sql, $values) { $this->db->query($sql . $_GET["in"]); }'),
    (1, 'class A { function a() { $this->row(); } private function row($in = LIVE) { $db->run("SELECT * FROM users WHERE $in"); } }'),
    # A private function that's called in another way.
    *((3, f"{kind} A {{ function a($ids, $other) {{ {IN}$this->row($ids, $in); {call}; }}\nprivate function row($ids, string $in) {{ {DELETE} }} }}")
      for kind, call in [("trait", "$a = 1"), ("class", "$this->ROW($ids, $x)"), ("class", "$other->row($ids, $x)"), ("class", "$this->$x($ids, $x)"), ("class", "$this->{$x}($ids, $x)"),
                         ("class", "map('self::row', $x)"), ("class", "map([$this, $x], $x)"), ("class", "$this->row(...$x)"),
                         ("class", "match (1) { map([$this, 'row'], $x) => 1 }"),
                         ("class", "$this->row(in: $x, ids: $in)")]),
    (2, "$limit = max(1, $_GET['limit']);\n$db->run(\"SELECT * FROM users LIMIT $limit\");"),
    (2, IN + '$db->all("SELECT * FROM users WHERE id IN ($in) AND name = \'$name\'", $ids);'),
    # A heredoc can hold any quote or bracket, so nothing after one is sure.
    (5, "$text = <<<X\nit's {\nX;\n" + IN + DELETE),
])
def test_other_php_sql_is_still_reported(line, text):
    assert php(text) == [line]


def test_a_review_reads_the_full_text_of_a_changed_php_file_that_builds_sql():
    files = parse_diff(EDIT.replace("app/db.py", "src/Users.php").replace('    cur.execute(f"SELECT * FROM {TABLE}")', "    " + DELETE))
    assert to_read(Policy(), files)[0] == files
    body = "\n" * 8 + "    pass\n    " + DELETE + "\n"
    found = [[f.line_start for f in patterns.check(files, contents)] for contents in (
        None, {"src/Users.php": "<?php " + IN.strip() + body}, {"src/Users.php": "<?php $in = $_GET['in'];" + body})]
    assert found == [[10], [], [10]]


@pytest.mark.parametrize("text", ["$in = " + "(" * 20_000, "$in = 'a'; " + "$in " * 10_000, "$in = implode(',', array_fill(0, " + "a," * 20_000,
                                  "".join(f"$a{n} = $a{n + 1} . '';" for n in range(3_000)) + '$db->run("DELETE FROM users WHERE id = $a0");',
                                  "$in = '" + "\\'" * 90_000, "/* " * 60_000, "function a():" * 14_000, "$in = 'a'; f(" + "$in," * 40_000 + "1);",
                                  "$in = '?'; $db->run(" + ".\n".join([DELETE[9:-9]] * 4_000) + ");", '$in = "' + "%'" * 90_000 + '";',
                                  # What isn't PHP, or not all of it.
                                  "$in = implode();", "$in = implode(array_map(fn($a), $b));", "$in = a(); " + DELETE + " function a() class B { }",
                                  "foreach ('DELETE FROM users WHERE id = 1') { } " + DELETE, DELETE + " fn /*"])
def test_hostile_php_takes_no_long_time_and_no_error(text):
    started = time.monotonic()
    php(text + "\n" + DELETE)
    assert time.monotonic() - started < 5
