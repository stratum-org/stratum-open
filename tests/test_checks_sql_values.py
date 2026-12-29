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
    cur.execute("SELECT " + columns + " FROM users u")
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
""", """
TABLE = "users"
def rows(cur):
    cur.execute(
        f"SELECT * FROM {TABLE} "
        f"WHERE id = ? LIMIT {5}"
    )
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
    ("import sqlite3", 'SELECT * FROM users WHERE name = {name.replace(chr(39), "")}'),
])
def test_a_quoted_value_counts_only_whole_and_where_doubling_is_enough(driver, query):
    text = f"{driver or 'import os'}\n{QUOTE.strip()}\ndef rows(cur, name):\n    cur.execute(f\"\"\"{query}\"\"\")"
    assert flagged(text) == [5]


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
    "$more = $ids === [] ? '' : ' AND id IN (' . implode(',', array_fill(0, count($ids), '?')) . ')';\n"
    '$db->run("SELECT * FROM users WHERE a = ?$more", $values);',
    IN + '$sql = "SELECT * FROM users WHERE id IN ($in)";\n$sql .= " AND b = ?";\n$db->run($sql);',
    # Numbers, which PHP makes sure of.
    '$limit = (int) $_GET["limit"];\n$db->run("SELECT * FROM users LIMIT $limit");',
    'function rows(int $limit) { $db->run("SELECT * FROM users LIMIT $limit"); }',
    # A constant, and a name that means something else in the next function.
    "class A {\nconst LIVE = 'gone = 0';\nfunction a() { $live = 'a = ? AND ' . self::LIVE;\n$db->run(\"SELECT * FROM users WHERE $live\"); }\n"
    "function b($live) { return $live; } }",
    # A private function that only gets the same row of `?`.
    "class A {\nfunction a($ids) { " + IN + "$out['b'] = $this->b($ids, $in); }\nprivate function b(array $ids, string $in) { " + DELETE + " } }",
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
                                  "".join(f"$a{n} = $a{n + 1} . '';" for n in range(3_000)) + '$db->run("DELETE FROM users WHERE id = $a0");'])
def test_hostile_php_takes_no_long_time_and_no_error(text):
    started = time.monotonic()
    php(text + "\n" + DELETE)
    assert time.monotonic() - started < 5
