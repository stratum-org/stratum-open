"""Whether a SQL string in a PHP file takes in only fixed text, numbers and
rows of `?`, as `sql_values.py` tells for Python:

    $in = implode(',', array_fill(0, count($ids), '?'));
    $db->run("DELETE FROM users WHERE id IN ($in)", $ids);

That's how a prepared statement takes a list, and the SQL rule judges one line,
so it sees only `$in`. PHP has no parser here, so this reads the few shapes it
knows, and every other one keeps its finding: a name counts when each thing its
function gives it is one of them.
"""

from __future__ import annotations

import re

_SINGLE = r"'(?:[^'\\]|\\.)*+'"
_INSIDE = rf"(?:[^()'\"]|{_SINGLE}|\((?:[^()'\"]|{_SINGLE}|\([^()'\"]*\))*\))"  # up to two brackets deep
_ARGUMENT = _INSIDE.replace("[^()'", "[^(),'", 1) + "*+"
_NUMBER = re.compile(r"(?<![\w\\|])(?:int|float|bool)\s+$")  # a parameter's type
_VALUE = r"(?:\$\w+(?:->\w+|\[[^\[\]]*\])*+(?!\s*(?:->|\(|\[))|\w+\([^()]*\)|\([^()]*\))"
_REPEATED = rf"str_repeat\(\s*'[?, ]*'\s*,{_INSIDE}+\)"
# One piece of text that can't hold what a stranger wrote.
_PIECE = re.compile(
    rf"""{_SINGLE}|\d++(?!\s*[*/+-])
    |(?:implode|join)\(\s*'[^'\\]*'\s*,\s*array_fill\(\s*\d+\s*,{_INSIDE}+?,\s*{_SINGLE}\s*\)\s*\)
    |{_REPEATED}|r?trim\(\s*{_REPEATED}\s*,\s*'[, ]*'\s*\)|substr\(\s*{_REPEATED}\s*,\s*-?\d+(?:\s*,\s*-?\d+)?\s*\)
    |\(\s*\$\w+\s*[*+-]\s*\d+\s*\)|\(int\)\s*{_VALUE}|(?:count|intval)\({_INSIDE}*\)""", re.VERBOSE)
_NAME = re.compile(r"\$(\w+)(?!\s*(?:->|\?->|\[|\(|::))")
_DOUBLE = re.compile(r'"((?:[^"\\]|\\.)*+)"', re.DOTALL)
# What a double-quoted string fills in: `$name` and `{$name}` are read, and `$row[id]`, `$row->id`, `{$f($x)}` and `${x}` aren't.
_FIELD = re.compile(r"\\.|(?P<braces>\{(?=\$))?\$(?P<name>[A-Za-z_]\w*)(?P<more>\[|\??->\w)?|(?P<other>\$\{)", re.DOTALL)
_CONDITION = re.compile(rf"(?:[^()?;,'\"]|{_SINGLE}|\({_INSIDE}*\)|\?\?)*?\?(?![?>-])\s*")
_JOIN = re.compile(r"\s*\.(?![=.\d])\s*")
_ASSIGNED_TO = re.compile(r"\$(\w+)\s*\.?=\s*$")
_ANYTHING = re.compile(r"\b(?:extract|parse_str|eval)\s*\(|\$\$|\$\{")  # these can give any name a value
# Calls that write to a variable they're given.
_CONSTANT = re.compile(r"self::([A-Za-z_]\w*)(?!\s*(?:\(|::|\[|->))")
# What shows where a function's parameters and body end: brackets, and the comments and strings that can have others in them.
_BRACKETS = re.compile(
    r"""/\*.*?\*/|(?://|\#(?!\[))[^\n]*|'(?:[^'\\]|\\.)*+'|"(?:[^"\\]|\\.)*+"|[(){};]"""
    r"""|(?<![\w$>:])(?P<function>(?:(?P<private>private)\s+)?(?:static\s+)?(?:function\b\s*&?\s*(?P<name>\w*)|fn\s*&?))\s*(?=\()""", re.DOTALL)
_WRITES = re.compile(r"\b(?:preg_match(?:_all)?|settype|exec|list|sscanf)\s*\([^;]*$")


class Values:
    """The names in one PHP file. Each answer is worked out once."""

    def __init__(self, text: str):
        self.text = text
        self.known: dict[tuple[str, tuple[int, int]], bool] = {}
        # A heredoc's text can have any quote or bracket in it, so nothing in its file is sure.
        self.any = bool(_ANYTHING.search(text)) or "<<<" in text
        self.functions: list[tuple[int, int]] = []  # where each function with a name starts and ends
        self.parameters: list[tuple[int, int, str]] = []  # where each function's start and end, and its name if it's private
        opened: list[tuple[str, re.Match] | None] = []  # for each bracket that's open, whether it holds a function's parameters or body
        head = body = None  # a function whose parameters, or whose body, come next
        for token in _BRACKETS.finditer(text) if not self.any else ():
            if token["function"]:
                head = token
            elif token[0] == "(":
                opened.append(("parameters", head) if head else None)
                head = None
            elif token[0] == "{":
                opened.append(("body", body) if body else None)
                body = None
            elif token[0] == ";":
                body = None  # an abstract function has none
            elif token[0] in ")}" and opened and (of := opened.pop()):
                if of[0] == "body":
                    self.functions.append((of[1].start(), token.end()))
                else:
                    self.parameters.append((of[1].end(), token.start(), (of[1]["name"] or "") if of[1]["private"] else ""))
                    body = of[1] if of[1]["name"] else None

    def _function(self, at: int) -> tuple[int, int]:
        """The function a place is in: its names are its own. Outside of one, or with one in another, it's the whole file."""
        around = [span for span in self.functions if span[0] <= at < span[1]]
        return around[0] if len(around) == 1 else (0, len(self.text))

    def fixed_at(self, start: int) -> bool:
        """Whether the string that starts here, all that's joined on after it and what it's assigned to are fixed."""
        before = self.text[max(0, start - 200):start]
        if self.any or before.rstrip().endswith("."):
            return False
        name = _ASSIGNED_TO.search(before)
        return self._joined(start) is not None and (not name or self._name(name[1], start))

    def _joined(self, at: int) -> int | None:
        """Where the pieces joined with `.` from here end, or None when one isn't fixed."""
        end = self._piece(at)
        while end is not None and (join := _JOIN.match(self.text, end)):
            end = self._piece(join.end())
        return end

    def _piece(self, at: int) -> int | None:
        text = self.text
        if match := _PIECE.match(text, at):
            return match.end()
        if match := _DOUBLE.match(text, at):
            return match.end() if self._filled(match[1], at) else None
        if match := _NAME.match(text, at):
            return match.end() if self._name(match[1], at) else None
        if match := _CONSTANT.match(text, at):
            given = re.search(rf"\bconst\s+(?:\w+\s+)?{match[1]}\s*=\s*", text)
            end = self._joined(given.end()) if given and at != given.end() else None
            return match.end() if end is not None and text[end:end + 50].lstrip().startswith(";") else None
        if text.startswith("(", at):
            end = self._either(at + 1)
            return end + 1 if end is not None and text.startswith(")", end) else None
        return None

    def _either(self, at: int) -> int | None:
        """Pieces, or `condition ? pieces : pieces`."""
        end = self._joined(at)
        if end is not None and not re.match(r"\s*[^\s;),]", self.text[end:end + 50]):
            return end
        if not (condition := _CONDITION.match(self.text, at)):
            return None
        end = self._joined(condition.end())
        other = re.compile(r"\s*:\s*").match(self.text, end) if end is not None else None
        return self._joined(other.end()) if other else None

    def _filled(self, body: str, at: int) -> bool:
        for field in _FIELD.finditer(body):
            if field["other"] or field["more"] or field["braces"] and not body.startswith("}", field.end()):
                return False
            if field["name"] and not self._name(field["name"], at):
                return False
        return True

    def _name(self, name: str, at: int) -> bool:
        key = (name, span := self._function(at))
        if key not in self.known:
            self.known[key] = False  # for a name that's made of itself
            uses = list(re.compile(rf"\${name}\b").finditer(self.text, *span))
            self.known[key] = any(self._gives(use) for use in uses) and all(self._keeps(name, use) for use in uses)
        return self.known[key]

    def _gives(self, use: re.Match) -> bool:
        """Whether this is where a name gets its value: an assignment, or a parameter."""
        return bool(re.compile(r"\s*=(?![=>])").match(self.text, use.end())) or self._declared(use) is not None

    def _declared(self, use: re.Match) -> tuple[int, int, str] | None:
        """The parameters that a use is one of."""
        return next((span for span in self.parameters if span[0] <= use.start() < span[1]), None)

    def _keeps(self, name: str, use: re.Match) -> bool:
        """Whether a name is still fixed after this use of it."""
        text, before = self.text, self.text[max(0, use.start() - 300):use.start()]
        if declared := self._declared(use):
            if _NUMBER.search(text, max(0, use.start() - 20), use.start()):
                return True  # PHP itself refuses anything else
            return bool(declared[2]) and self._passed(name, declared[2], text.count(",", declared[0], use.start()))
        if gives := re.compile(r"\s*\.?=(?![=>])\s*").match(text, use.end()):
            end = self._either(gives.end())
            return end is not None and bool(re.match(r"\s*[;),]", text[end:end + 50]))
        if re.compile(r"\s*(?:\[[^\]]*\]\s*)*(?:\?\?|[-+*/.])?=(?![=>])|\s*\[\s*\]").match(text, use.end()):
            return False
        statement = re.split(r"[;{}]", before)[-1]
        if re.search(r"(?<!&)&\s*(?:\.\.\.)?$|\b(?:global|static|as|catch)\b[^;]*$", statement) or _WRITES.search(statement):
            return False
        if re.search(r"[\[,(]\s*$", before) and re.compile(r"[^;{}()]{0,1000}[\])]\s*=(?![=>])").match(text, use.end()):
            return False  # `[$in, $x] = ...`
        if join := _JOIN.match(text, use.end()):  # more text joined on to it
            return self._joined(join.end()) is not None
        return True

    def _passed(self, name: str, function: str, at: int) -> bool:
        """Whether each call of a private method passes the same name on, in its place, and it's fixed there."""
        calls = list(re.finditer(rf"(?:\$this->|\b(?:self|static)::){function}\s*\(", self.text))
        named = re.search(rf"(?:,\s*|::)['\"]?{function}['\"]\s*[\])]", self.text)  # `[$this, 'name']` can be called from anywhere
        return bool(calls) and not named and all(
            re.compile(rf"(?:{_ARGUMENT},){{{at}}}\s*\${name}\s*[,)]").match(self.text, call.end()) and self._name(name, call.start())
            for call in calls)
