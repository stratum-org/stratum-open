"""Whether a SQL string in a PHP file takes in only fixed text, numbers and
rows of `?`, as `sql_values.py` tells for Python:

    $in = implode(',', array_fill(0, count($ids), '?'));
    $db->run("DELETE FROM users WHERE id IN ($in)", $ids);

That's how a prepared statement takes a list, and the SQL rule judges one line,
so it sees only `$in`. Python can't parse PHP, so this splits the file into
tokens and knows a few shapes of them: a name counts when every place that its
function has it in is one of these. So do an array whose values all count, and
a function of the file, when no other class can have its own, that gives back
only what counts. Any other shape keeps its finding, and so does all of a file
that can't be split up for sure.
"""

from __future__ import annotations

import itertools
import re
from bisect import bisect_left
from collections.abc import Callable
from typing import NamedTuple

_LETTER = r"[0-9A-Za-z_\x80-\U0010ffff]"
_WORD = rf"(?![0-9]){_LETTER}++"
_CODE = re.compile(
    rf"""(?:[ \t\r\n]++|/\*.*?(?:\*/|\Z)|(?://|\#(?!\[))(?:(?!\?>)[^\r\n])*+)*+(?P<token>\Z
    |'(?:[^'\\]|\\.)*+'|\?>.*?(?:<\?(?:php(?=\s|\Z)|=|(?!xml))|\Z)|<<<
    |\${_WORD}|\\?{_WORD}(?:\\{_WORD})*+\\?|\d\w*+(?:\.\d\w*+)?+
    |\([ \t]*(?:int(?:eger)?|bool(?:ean)?|float|double|real|string)[ \t]*\)
    |\#\[|\?->|\?:|->|::|=>|\.\.\.|<=>|(?:\?\?|\*\*|<<|>>|[-+*/%.&|^])=|[=!]==?|<>|[<>]=|&&|\|\||\?\?|\+\+|--|\*\*|<<|>>|.)""",
    re.VERBOSE | re.DOTALL | re.IGNORECASE)
# A string's text up to the next value in it, or to its end.
_STRINGS = {quote: re.compile(
    rf"""(?P<text>(?:[^\\${{{quote}]|\\.|\$(?!{_WORD}|\{{)|\{{(?!\$))*+)(?:(?P<end>{quote})|(?P<code>\{{(?=\$))|\$\{{(?P<braced>{_WORD})\}}
    |\$(?P<name>{_WORD})(?P<part>\[[^\]\n]*\]|\??->{_WORD})?)""", re.VERBOSE | re.DOTALL) for quote in '"`'}
_OPERAND = re.compile(rf"['\"`$([{{\\]|{_LETTER}|\??->|::")  # what a value is written with, when there's no operator in it
_CLOSES = {"(": ")", "[": "]", "{": "}", "#[": "]"}
_STOPS = {";", ",", ")", "]", "}", '"', "as", "and", "or", "xor"}  # what an expression can end at
_MEMBER = {"->", "?->", "::"}
_NAMES = _MEMBER | {"function"}  # any word can be a name after one of these
_ASSIGNS = {"=", ".=", "+=", "-=", "*=", "/=", "%=", "**=", "??=", "&=", "|=", "^=", "<<=", ">>="}
_COMPARES = {"==", "===", "!=", "!==", "<>", "<", ">", "<=", ">=", "<=>", "&&", "||"}  # they give true, false or a number
_ARITHMETIC = {"+", "-", "*", "/", "%", "**"}
_NUMERIC = {"(int)", "(integer)", "(float)", "(double)", "(real)", "(bool)", "(boolean)", "!"}
_INCLUDES = {"include", "include_once", "require", "require_once"}
_ANYTHING = {"extract", "eval", "get_defined_vars", "goto"}  # these can give any name a value, take it, or skip where it gets one
_LEADS = {"return", "echo", "print", "else", "do", "case", "default", "throw", "yield", "try", "finally"}  # an expression follows
_NO_CALL = _LEADS | _INCLUDES | {"and", "or", "xor", "new", "clone", "instanceof"}  # a bracket after one of these is only a bracket
_BLOCKS = {"if", "elseif", "while", "for", "foreach", "switch", "catch", "declare"}
_LOOKS = {"if", "elseif", "while", "for", "switch", "match", "isset", "empty", "unset", "die", "exit", "use"}  # they change nothing
_MODIFIERS = {"public", "protected", "private", "static", "final", "abstract", "readonly"}
# PHP's and WordPress's functions that give a number, or a value with only what's in these of their arguments. Not `array_keys`: keys aren't looked at.
_MADE_OF = {**dict.fromkeys(("count", "sizeof", "intval", "floatval", "absint", "wp_parse_id_list", "strlen"), slice(0)),
            **dict.fromkeys(("trim", "rtrim", "ltrim", "substr", "strtolower", "strtoupper", "date", "gmdate", "str_repeat"), slice(1)),
            **dict.fromkeys(("array_values", "array_unique", "array_filter", "array_reverse", "array_slice"), slice(1)),
            **dict.fromkeys(("implode", "join", "array_merge", "sprintf", "max", "min"), slice(None)), "array_fill": slice(2, 3)}
_CUTS = {"trim", "rtrim", "ltrim", "substr", "strtolower", "strtoupper", "date", "gmdate", "sprintf"}
_TO_NUMBER = {"'intval'", "'floatval'", "'absint'"}  # what `array_map` can do to each value
_NUMBERS = re.compile(r"""'(?:[^%\\]|\\[$nrt'"]|%%|%(?:\d++\\?\$)?+(?:[-+ 0]|'.)*+\d*+(?:\.\d+)?+[bdeEfFgGouxX])*'""", re.DOTALL)  # a format for them
# What takes a query as it is: a database's methods, and PHP's own functions for one.
_RUNS = re.compile(r"(?:(?:(?:do|try|real|multi|create|createnative)?_?query|exec(?:ute)?|fetch|select)"
                   r"(?:_?(?:all|one|rows?|first|col(?:umn)?|single|scalar|key|value|pairs|assoc(?:iative)?|numeric|array|object|result|update|statement|query|ordie))*"
                   r"|prepare|run|statement|get_(?:results|var|col|row)|all|one|val|row|col|cell|column|first|single)$")
_RUNS_PLAIN = re.compile(r"(?:db|mysqli?|pg|sqlsrv|odbc)_(?:\w+_)?(?:query|prepare|execute)(?:_params|_range)?$|mysqli_stmt_(?!bind_result)")
_LOGS = re.compile(r"(?:die|exit|error_log|trigger_error|debug|info|notice|warning|error|critical|log|.*(?:exception|error))$")  # a query is only text here
# The names of WordPress's tables, which its database object keeps.
_WORDPRESS = re.compile(r"(?:base_)?prefix$|get_blog_prefix$|tables$|(?:post|comment|term|user|blog|site)(?:s|meta)$|site$|options$|links$|signups$"
                        r"|term_(?:taxonomy|relationships)$|registration_log$|(?:site)?categories$|(?:post|link)2cat$")
_SUPERGLOBAL = re.compile(r"\$(?:_[A-Z]+|GLOBALS|this)$")
_BARE = re.compile(r"%(?!s)[-+ 0-9.$\\]*+(?:'.[-+ 0-9.$\\]*+)?s")  # WordPress puts no quotes around the value of a `%1$s`, only of a `%s`
# A prepared query is safe only whole: cut, it can lose a quote. `READ` is for a use of a name that puts nothing in it.
UNKNOWN, PREPARED, FIXED, READ = range(4)


class _Function(NamedTuple):
    name: str
    start: int
    holder: int  # the bracket around it: a class's, for a method
    private: bool
    parameters: list[int]


def _once(answer: Callable[..., int]) -> Callable[..., int]:
    """Work each answer out once. Until there is one it's no, for what's made of itself."""
    def kept(self: Values, *of: object) -> int:
        key = (answer, *of, self.now, self.passed)
        if key not in self.known:
            self.known[key] = UNKNOWN
            self.known[key] = answer(self, *of)
        return self.known[key]
    return kept


class Values:
    """The names in one PHP file."""

    def __init__(self, text: str):
        self.lines = [*itertools.accumulate((len(line) + 1 for line in text.split("\n")), initial=2)]  # where each starts, after a `?>`
        self.tokens: list[str] = []
        self.pairs: dict[int, int] = {}  # each opening bracket's closing one, and the other way around
        self.strings: dict[int, int] = {}  # where a string starts in the text, and its token
        # For each token: the bracket it's in, where its expression starts, how many commas are before it, and its function.
        self.around: list[int] = []
        self.begins: list[int] = []
        self.places: list[int] = []
        self.within: list[int] = []
        self.ends: dict[int, int] = {}  # where an expression ends
        self.uses: dict[str, list[int]] = {}
        self.outside: set[int] = set()  # uses in a `global` or a `static`
        self.includes: list[int] = []
        self.returns: list[int] = []
        self.nameless: set[int] = set()  # the ones of a `function () { ... }`
        self.functions: dict[str, list[_Function]] = {}
        self.starts: dict[int, _Function] = {}
        self.spans: dict[int, int] = {}  # where each function starts and ends
        self.parameters: dict[int, tuple[_Function | None, int, int]] = {}  # its function, its place, and where its type starts
        self.classes: dict[int, str] = {}  # the bracket of each class, and what it is
        self.calls: dict[str, list[int]] = {}
        self.written: set[str] = set()  # properties that get a value, and functions that can give one to what they're passed
        self.dynamic = False  # whether a method is called by a name that's worked out
        self.imported: set[str] = set()
        self.known: dict[tuple, int] = {}
        self.now: tuple | None = None  # the name whose uses are being looked at, its function, and what it's taken to hold there
        self.passed: tuple | None = None  # the same for the parameter that a query is being followed into, or the function it comes out of
        self.unsure = not self._read("?>" + text) or not self._arrange()

    def fixed_at(self, number: int, column: int) -> bool:
        """Whether the string that starts here, and all that it's put together with, are fixed."""
        at = self.strings.get(self.lines[number - 1] + column)
        try:
            return not self.unsure and at is not None and bool(self._stays(self.begins[at]))
        except RecursionError:  # names made of names, hundreds deep
            self.unsure = True
            return False

    # ── the file's tokens ────────────────────────────────────────────────

    def _read(self, text: str) -> bool:
        """Split the text up, without its comments. A string reads as its text and its values, joined: `" 'a = ' . $a . '' "`.
        False when there's something in it that isn't sure, or that can change any name."""
        tokens, opened, string, at = self.tokens, [], None, 0
        while at < len(text):
            match = (string or _CODE).match(text, at)
            if not match or len(opened) > 100:
                return False
            at = match.end()
            if string:
                tokens.append(f"'{match['text']}'")
                if match["end"] is not None:
                    self._pair(opened[-1][0], len(tokens))
                    tokens.append(tokens[opened.pop()[0]])
                    string = None
                    continue
                tokens.append(".")
                if match["code"]:
                    opened.append((len(tokens), "}", string))
                    tokens.append("(")
                    string = None
                    continue
                tokens.append("$" + (match["name"] or match["braced"]))
                if (part := match["part"] or "").startswith("["):
                    self._pair(len(tokens), len(tokens) + 2)
                    tokens += ["[", "''", "]"]
                elif part:
                    tokens += ["->", part.lstrip("?->").lower()]
                tokens.append(".")
                continue
            token = match["token"]
            if not token:
                break
            if token[0] in "'\"`":
                string = _STRINGS.get(token)
                self.strings[match.start("token")] = len(tokens)
            if string or token in _CLOSES:
                end = _CLOSES.get(token)
                if token == "(" and tokens[-1] in ("array", "list") and tokens[-2] not in _NAMES:  # the old way to write `[`
                    tokens.pop()
                    token = "["
                opened.append((len(tokens), end, None))
            elif token in ")]}":
                if not opened or opened[-1][1] != token:
                    return False
                start, _, string = opened.pop()
                self._pair(start, len(tokens))
                if string:  # the end of a value in a string
                    tokens += [")", "."]
                    continue
                token = "]" if tokens[start] == "[" else token
            elif token in ("'", "$", "\\", "<<<") or token[:2] == "?>" and token.endswith("<?"):  # `<?` is code or not, by PHP's settings
                return False
            elif token == "&" and tokens[-1] in ("function", "fn"):  # `function &name()`
                continue
            elif token[:2] == "?>":
                token = ";"
            elif token[0] not in "'$":
                token = "".join(token.split()).lower().lstrip("\\")
                if token in _ANYTHING and tokens[-1] not in _NAMES:
                    return False
            tokens.append(token)
        tokens.append(";")
        return not opened

    def _pair(self, start: int, end: int) -> None:
        self.pairs[start], self.pairs[end] = end, start

    def _arrange(self) -> bool:
        """Note where everything is. False when that isn't sure."""
        tokens, pairs = self.tokens, self.pairs
        around, begin, places, choices, coming, outside, nameless = -1, 0, 0, 0, None, False, False  # in the brackets that a token is in
        outer: list[tuple] = []
        inside, bodies, importing = [-1], set(), False
        for i, token in enumerate(tokens):
            last, after = tokens[i - 1], tokens[min(i + 1, len(tokens) - 1)]
            if after == "(":
                self.calls.setdefault(token, []).append(i)
            opening = pairs.get(i, i)
            if opening < i:
                self.ends[begin] = i
                around, begin, places, choices, coming, outside, nameless = outer.pop()
            self.around.append(around)
            self.begins.append(begin)
            self.places.append(places)
            self.within.append(inside[-1])
            if opening < i:
                if token == "}" and self._is_block(opening):
                    begin, choices, outside = i + 1, 0, False
                elif tokens[opening] == "#[" or token == ")" and tokens[opening - 1] in _BLOCKS and tokens[opening - 2] not in _MEMBER:
                    self.ends[begin] = i + 1
                    begin = i + 1
                if i in bodies:
                    self.spans[inside.pop()] = i
            elif opening > i:
                inner = nameless
                if token == "{" and last in _MEMBER:
                    self.dynamic = True
                elif token == "{" and self._is_block(i):
                    if last[0] == "$" or last == "]":  # `$text{0}`, before PHP 8
                        return False
                    self.ends[begin] = i
                    if isinstance(coming, str):
                        self.classes[i] = coming
                    elif coming:
                        bodies.add(opening)
                    inner, coming = nameless if coming is None else coming == 0, None
                outer.append((around, begin, places, choices, coming, outside, nameless))
                around, begin, places, choices, coming, outside, nameless = i, i + 1, 0, 0, None, False, inner
            elif token in (";", ",", "=>", "as", "and", "or", "xor") or token == ":" and not choices:
                if last in ("$this", "class", "__class__") and token == "," and tokens[around] == "[":
                    self.dynamic |= after[0] != "'" or tokens[i + 2] not in _STOPS  # `[$this, $name]`
                self.ends[begin] = i
                begin, places, choices = i + 1, places + (token == ","), 0
                if token == ";":
                    if coming in self.starts:  # a method without a body
                        self.spans[inside.pop()] = i
                    coming, outside, importing = None, False, False
            elif token in ("?", ":"):
                choices += 1 if token == "?" else -1
            elif token[0] == "$":
                if last in _MEMBER:
                    self.dynamic |= after in ("(", "[")
                elif around not in self.classes:
                    self.uses.setdefault(token, []).append(i)
                    if outside:
                        self.outside.add(i)
            elif importing:
                if "\\" in token or last == "as" or around >= 0:
                    self.imported.add(token.rsplit("\\", 1)[-1])
            elif last in _NAMES:
                if tokens[self._after(i)] in _ASSIGNS or tokens[i - 3] in ("&", "as") or self._unpacks(around):
                    self.written.add(token)
            elif token in ("function", "fn"):
                name = after if re.match(_LETTER, after) else ""
                if tokens[at := i + 1 + bool(name)] != "(":
                    continue
                function = None
                if name:
                    first = i
                    while tokens[first - 1] in _MODIFIERS:
                        first -= 1
                    function = self.starts[i] = _Function(name, i, around, "private" in tokens[first:i], [])
                    self.functions.setdefault(name, []).append(function)
                    inside.append(i)
                    coming = i
                elif token == "function":
                    coming = 0
                for place, (first, end) in enumerate(self._cut(at + 1, pairs[at], ",")):
                    for use in range(first, end):
                        if tokens[use][0] == "$":
                            self.parameters[use] = function, place, first
                            self.written.update([name] if "&" in tokens[first:use] else [])
                            if function:
                                function.parameters.append(use)
                            break
            elif token in ("class", "trait", "interface", "enum") and re.match(_LETTER, after) or token == "class" and after in ("(", "{"):
                coming = token
            elif token == "use" and around in self.classes:
                self.classes[around] = "trait"  # a trait's code can call what's in this class
            elif token == "use" and after != "(":
                importing = True
            elif token in ("global", "static") and after[0] == "$":
                outside = True
            elif token in _INCLUDES:
                self.includes.append(i)
            elif token == "&" and self._unpacks(around):  # `[&$name] = $other;`
                return False
            elif token in ("parse_str", "mb_parse_str") and after == "(" and len(self._arguments(i + 1) or ()) < 2:
                return False  # it gives any name a value
            elif token in ("return", "yield"):
                self.returns.append(i)
                if nameless:
                    self.nameless.add(i)
            if token in _LEADS and last not in _NAMES or token in ("!", "@") and begin == i:
                self.ends[begin] = i
                begin = i + 1
        self.named = {token[1:-1].rsplit("::", 1)[-1].lower() for i, token in enumerate(tokens)  # what a callable could name: not a key
                      if token[0] == "'" and tokens[i + 1 + (tokens[i - 1] == '"')] != "=>" and (tokens[i - 1] != "[" or self.begins[i - 1] == i - 1)}
        self.dynamic |= any(token.endswith("::'") for token in tokens)
        return len(inside) == 1

    def _is_block(self, opening: int) -> bool:
        """Whether a `{` opens statements, and isn't a part of a `match` or a name."""
        tokens = self.tokens
        if tokens[opening - 1] != ")":
            return tokens[opening - 1] not in _MEMBER
        start = self.pairs[opening - 1]
        return tokens[start - 1] != "match" or tokens[start - 2] in _NAMES

    def _cut(self, start: int, end: int, at: str | set[str]) -> list[tuple[int, int]]:
        """What's between these tokens, not counting the ones in brackets."""
        parts, i = [], start
        while i < end:
            if self.tokens[i] in at:
                parts.append((start, i))
                start = i + 1
            i = self.pairs.get(i, i) + 1
        return [*parts, (start, end)]

    # ── the query ────────────────────────────────────────────────────────

    @_once
    def _stays(self, begin: int, name: tuple | None = None) -> bool:
        """Whether an expression with a query in it, the one `name` holds if it's given, has nothing unknown in it, and nothing
        unknown is put together with it around there, or later by a name that it's given."""
        tokens, end, around = self.tokens, self.ends[begin], self.around[begin]
        before, last = tokens[around - 1], tokens[around - 2]
        if name and tokens[around] == "(" and _LOGS.match(before):
            return True
        level = self._level(begin, end)
        if level == UNKNOWN or tokens[end] not in _STOPS:
            return False
        for first, stop in self._cut(begin, end, _ASSIGNS)[:-1]:
            given = tokens[first], self.within[first]
            if self._after(first) != stop or given != name and not self._carried(*given):
                return False
        if around < 0 or tokens[around] == "{" and self._is_block(around):
            return self._given_back(begin - 1, level)
        if tokens[around] == "(" and last not in _MEMBER:
            if before == "foreach":  # over a prepared statement's rows
                return name is not None and end == begin + 1 and self._is_statement(*name)
            if before in _LOOKS | _BLOCKS:
                return True
        if tokens[around] == "[" and tokens[around - 1] == "return" and tokens[self.pairs[around] + 1] == ";":  # `return [$sql, $values];`
            return self._given_back(around - 1, UNKNOWN, self.places[begin])
        if before in ("array_map", "array_filter") or tokens[begin - 1] == ":" and before in self.functions:  # a callback, or `name: $sql`
            return False
        if not self._handed(before, self.places[begin], level):
            return False
        if (tokens[around] == "(" and (_RUNS if last in _MEMBER else _RUNS_PLAIN).match(before)
                and ("prepare" not in before or tokens[self.pairs[around] + 1] in ("->", "?->"))):
            return True
        return self._stays(self.begins[around], name)

    @_once
    def _carried(self, name: str, scope: int) -> bool:
        """Whether a name that holds the query is fixed, and nothing unknown is put together with it anywhere."""
        by_name = "compact" in self.calls and name[1:].lower() in self.named  # `compact('sql')`
        return not by_name and self._name(name, scope) != UNKNOWN and all(
            self._stays(self.begins[use], (name, scope)) for use in self._uses(name, scope)
            if not (use in self.parameters or self.tokens[use + 1] in ("->", "?->") or self._unpacks(self.around[use])
                    or use == self.begins[use] and self.tokens[self._after(use)] in _ASSIGNS))

    @_once
    def _handed(self, function: str, place: int, level: int) -> bool:
        """The same for a query that's passed to a function, as far as this file has it."""
        before, fine = self.passed, True
        for _, start, _, _, parameters in self.functions.get(function, ()):
            fine = fine and not self.calls.keys() & {"func_get_args", "func_get_arg"}  # they take it without a name
            for use in parameters[place:place + 1] or parameters[-1:]:
                name = self.tokens[use], start
                self.passed = *name, level
                fine = (fine and self.tokens[use - 1] != "..." and self._carried(*name)
                        and all(self._keeps(other) for other in self._uses(*name) if other != use))
        self.passed = before
        return fine

    def _given_back(self, at: int, level: int, place: int | None = None) -> bool:
        """The same for a query in the statement that this token starts, as far as this file has what gets it."""
        function = self.starts.get(self.within[at])
        if self.tokens[at] != "return" or at in self.nameless:  # nothing is known of what gets a generator's or a nameless function's
            return self.tokens[at] not in ("return", "yield", "=>")
        return not function or self._called(function.name, level, place)

    @_once
    def _called(self, function: str, level: int, place: int | None) -> bool:
        """The same for a query that a function of this file returns, alone or in one place of a list."""
        if self.dynamic or function in self.named:
            return False
        calls = [self.begins[call] for call in self.calls[function] if self.tokens[call - 1] != "function"]
        if place is not None:  # `[$sql, $values] = $this->name();`
            return all(self._unpacks(begin) and place < len(parts := self._cut_list(begin))
                       and self._carried("".join(self.tokens[slice(*parts[place])]), self.within[begin]) for begin in calls)
        before, self.passed = self.passed, (function, None, level)
        fine = all(map(self._stays, calls))
        self.passed = before
        return fine

    @_once
    def _is_statement(self, name: str, scope: int) -> bool:
        """Whether a name only ever holds what `prepare(...)` gives, and not a list of that."""
        given = [(self._after(use) + 1, self.ends[self.begins[use]]) for use in self._uses(name, scope) if self.tokens[self._after(use)] in _ASSIGNS]
        return bool(given) and all(self._plain(start, end) and self.tokens[self.pairs.get(end - 1, 0) - 1] in ("prepare", "mysqli_prepare")
                                   for start, end in given)

    # ── what an expression can hold ──────────────────────────────────────

    @_once
    def _level(self, start: int, end: int) -> int:
        """What an expression can hold: one of the values in `a ? b : c`, `a ?: b` and `a ?? b`, whichever it is."""
        if len(self._cut(start, end, _INCLUDES | {"yield"})) > 1:  # they take all that's after them, and can give anything
            return UNKNOWN
        return min(self._assigned(*part) for first, stop in self._cut(start, end, {"?", ":"}) if stop == end or self.tokens[stop] != "?"
                   for part in self._cut(first, stop, {"??", "?:"}))

    def _assigned(self, start: int, end: int) -> int:
        *targets, (start, end) = self._cut(start, end, _ASSIGNS)
        for first, stop in targets:
            if not self._plain(first, stop) or self.tokens[stop] != "=" and self._piece(first, stop) != FIXED:
                return UNKNOWN
        if len(self._cut(start, end, _COMPARES)) > 1:
            return FIXED
        levels = {first: self._piece(first, stop) for first, stop in self._cut(start, end, {"."})}
        if prepared := [first for first, level in levels.items() if level == PREPARED]:  # it has its own quotes, so it can't stand between two
            for first, stop in itertools.pairwise([start, *prepared, end]):
                if (text := "".join(self.tokens[first:stop])).count("'") % 2 or text.count('"') % 2:
                    return UNKNOWN
        return min(levels.values())

    def _piece(self, start: int, end: int) -> int:
        tokens, terms = self.tokens, self._cut(start, end, _ARITHMETIC)
        if len(terms) > 1:  # a number, but `+` puts two arrays together
            if any(tokens[stop] != "+" for _, stop in terms[:-1]) or any(first == stop or tokens[first][0].isdigit() or tokens[first] in _NUMERIC
                                                                         for first, stop in terms):
                return FIXED
            return FIXED if all(self._piece(*term) == FIXED for term in terms) else UNKNOWN
        number = False
        while start < end and tokens[start] in _NUMERIC | {"(string)", "@"}:
            number |= tokens[start] in _NUMERIC
            start += 1
        if start == end or not self._plain(start, end):
            return UNKNOWN
        return FIXED if number else self._operand(start, end)

    def _plain(self, start: int, end: int) -> bool:
        """Whether there's no operator here."""
        while start < end and _OPERAND.match(self.tokens[start]):
            start = self.pairs.get(start, start) + 1
        return start == end

    def _operand(self, start: int, end: int) -> int:
        tokens, first, final = self.tokens, self.tokens[start], self.tokens[end - 1]
        if end == start + 1:
            if first[0] == "$":
                return self._name(first, self.within[start])
            return FIXED if first[0] in "'0123456789" and not _BARE.search(first) or first in ("true", "false", "null") else UNKNOWN
        if end == start + 3 and tokens[start + 1] == "::" and re.match(_LETTER, final):
            return FIXED  # a class's constant: PHP takes only fixed values for one
        opening = self.pairs.get(end - 1, end)
        if first == "$wpdb" and start + 3 in (end, opening) and _WORDPRESS.match(tokens[start + 2]) and tokens[start + 2] not in self.written:
            return FIXED
        if opening == start and first == "[":
            values = [self._cut(*part, {"=>"})[-1] for part in self._cut(start + 1, end - 1, ",") if part[0] < part[1]]  # without their keys
            return min((self._level(first + (tokens[first] == "..."), stop) for first, stop in values), default=FIXED)
        if opening == start:
            return self._level(start + 1, end - 1) if first in ('"', "(") and end > start + 2 else UNKNOWN
        if start < opening and final == "]":  # a place in a value
            return _whole(self._operand(start, opening))
        if final != ")" or opening < start:
            return UNKNOWN
        given, called = self._arguments(opening), tokens[opening - 1]
        if self.passed and self.passed[:2] == (called, None):
            return self.passed[2]
        if tokens[opening - 2] in _MEMBER and called == "prepare" and called not in self.functions or opening == start + 1 and called == "mysqli_prepare":
            query = self._cut(opening + 1, end - 1, ",")[called != "prepare":][:1]  # what comes after it can be `...$values`
            return min(PREPARED, self._level(*query[0])) if query else UNKNOWN
        if function := self._own(start, end):
            return self._apart(self._returned, function.start, self.spans[function.start])
        if opening > start + 1 or not given or not self._is_php(called):
            return UNKNOWN
        if called == "array_map":
            return self._mapped(*given[0])
        if called == "sprintf" and _NUMBERS.fullmatch(text := self._text(*given[0])) and not _BARE.search(text):
            return FIXED
        if called not in _MADE_OF:
            return UNKNOWN
        level = min((self._level(*part) for part in given[_MADE_OF[called]]), default=FIXED)
        cuts = called in _CUTS or called in ("implode", "join") and {"'", '"'} & set(self._text(*given[0])[1:-1])  # `implode("','", $all)`
        return _whole(level) if cuts else level

    def _text(self, start: int, end: int) -> str:
        """The token of a string with no values in it."""
        quoted = self.tokens[start] == '"'
        return self.tokens[start + quoted] if end == start + 1 + 2 * quoted else ""

    def _mapped(self, start: int, end: int) -> int:
        """What `array_map` gives with a function: `'intval'`, `fn($id) => '?'` or `function ($id) { return '?'; }`."""
        start += self.tokens[start] == "static"
        if self.tokens[start] == "fn":
            return self._level(self._cut(start, end, {"=>"})[-1][0], end)
        return self._returned(start, end) if self.tokens[start] == "function" else FIXED if self._text(start, end) in _TO_NUMBER else UNKNOWN

    def _own(self, start: int, end: int) -> _Function | None:
        """The function of this file that a call runs. A method that another class can have its own of isn't sure."""
        tokens, opening = self.tokens, self.pairs.get(end - 1, end)
        if tokens[end - 1] != ")":
            return None
        if opening == start + 1:
            found = [function for function in self._plain_functions(tokens[start]) if function.holder < 0 and tokens[start] not in self.imported]
        elif opening == start + 3 and tokens[start] in ("$this", "self") and self.within[start] in self.starts:
            holder = self.starts[self.within[start]].holder
            found = [function for function in self.functions.get(tokens[start + 2], ()) if function.holder == holder
                     and (function.private or tokens[start] == "self") and self.classes.get(holder) in ("class", "enum")]
        else:
            found = []
        return found[0] if len(found) == 1 else None

    @_once
    def _returned(self, start: int, end: int, place: int | None = None) -> int:
        """What the function here gives back, or what's in one place of the list that it does."""
        level = FIXED
        for at in self.returns[bisect_left(self.returns, start):bisect_left(self.returns, end)]:
            first, stop = at + 1, self.ends[at + 1]
            if self.tokens[at] == "yield":
                return UNKNOWN
            if place is not None:
                parts = self._cut_list(first) if self.tokens[first] == "[" and self.pairs[first] == stop - 1 else []
                if place >= len(parts):
                    return UNKNOWN
                first, stop = parts[place]
            level = min(level, self._level(first, stop) if self.tokens[first] != ";" else FIXED)
        return level

    @_once
    def _cut_list(self, opening: int) -> list[tuple[int, int]]:
        """The values in a `[...]` that has no keys."""
        parts = self._cut(opening + 1, self.pairs[opening], ",")
        return [] if any(self.tokens[start] == "..." or len(self._cut(start, end, {"=>"})) > 1 for start, end in parts) else parts

    def _unpacks(self, opening: int) -> bool:
        """Whether a bracket is the one of `[$name, $other] = ...`."""
        return self.tokens[opening] == "[" and self.begins[opening] == opening and self.tokens[self.pairs[opening] + 1] == "="

    def _apart(self, answer: Callable[..., int], *of: object) -> int:
        """An answer that isn't about the names that are being looked at now."""
        before, self.now, self.passed = (self.now, self.passed), None, None
        level = answer(*of)
        self.now, self.passed = before
        return level

    def _arguments(self, opening: int) -> list[tuple[int, int]] | None:
        """What a call passes, when each one goes to the parameter in its place."""
        given = [part for part in self._cut(opening + 1, self.pairs[opening], ",") if part[0] < part[1]]
        placed = all(self.tokens[start] != "..." and self.tokens[start + 1] != ":" for start, _ in given)
        return given if placed else None

    def _plain_functions(self, name: str) -> list[_Function]:
        return [function for function in self.functions.get(name, ()) if function.holder not in self.classes]

    def _is_php(self, name: str) -> bool:
        """Whether a function is PHP's own, as far as this file tells."""
        return name not in self.imported and not self._plain_functions(name)

    # ── names ────────────────────────────────────────────────────────────

    def _uses(self, name: str, scope: int) -> list[int]:
        """Where a function has a name. Outside of one it's the whole file."""
        uses = self.uses.get(name, [])
        return uses[bisect_left(uses, scope):bisect_left(uses, self.spans.get(scope, len(self.tokens)))]

    def _after(self, use: int) -> int:
        """What comes after a name and the places in it, as in `$name[0]['x']`."""
        use += 1
        while self.tokens[use] == "[":
            use = self.pairs[use] + 1
        return use

    def _name(self, name: str, scope: int) -> int:
        """What a name can hold in a function."""
        for held in (self.now, self.passed):
            if held and held[:2] == (name, scope):
                return held[2]
        before, level = (self.now, self.passed), FIXED
        while level and (not self.now or self.now != (name, scope, level)):  # again when it holds less than it was taken to
            self.now = name, scope, level
            level = self._kept(name, scope)
        self.now, self.passed = before
        return level

    @_once
    def _kept(self, name: str, scope: int) -> int:
        uses = self._uses(name, scope)
        level = min(map(self._keeps, uses)) if self._starts_here(name, scope, uses) else UNKNOWN
        return level if level != READ else UNKNOWN

    def _starts_here(self, name: str, scope: int, uses: list[int]) -> bool:
        """Whether this file gives a name its first value: a file that's included, or that includes this one, has the same names."""
        tokens = self.tokens
        if not uses or _SUPERGLOBAL.match(name) or scope < 0 and "$GLOBALS" in self.uses:
            return False
        end = self.spans.get(scope, len(tokens))
        included = self.includes[bisect_left(self.includes, scope):bisect_left(self.includes, end)]
        if scope >= 0 and not included:
            return True
        # Its first use has to be a `$name = ...` that always runs, and isn't `$name = $name ?? ''`.
        first, second = [*uses, end][:2]
        return (tokens[first + 1] == "=" and tokens[first - 1] in (";", "{", "}") and self.pairs.get(self.around[first], len(tokens)) == end
                and self.ends[self.begins[first]] < second and (not included or included[-1] < first))

    def _keeps(self, use: int) -> int:
        """What a name can hold after this use of it, if that's all there was."""
        tokens, after = self.tokens, self._after(use)
        if use in self.parameters:
            return self._parameter(use)
        if use in self.outside or tokens[use - 1] == "&":
            return UNKNOWN
        if tokens[after] in _ASSIGNS:
            return self._level(after + 1, self.ends[self.begins[use]])
        value, around = use, self.around[use]
        while tokens[around] == "[" and self.begins[around] == around:
            if self._unpacks(around):
                start, end = self.pairs[around] + 2, self.ends[around]
                function = self._own(start, end) if value == use and tokens[use - 1] in ("[", ",") else None
                return self._apart(self._returned, function.start, self.spans[function.start], self.places[use]) if function else UNKNOWN
            value, around = around, self.around[around]
        called = tokens[around - 1]
        if around < 0 or tokens[around] != "(":
            return READ
        if called in ("foreach", "catch") and tokens[around - 2] not in _MEMBER:
            if tokens[use + 1] == ")":
                return _whole(self._level(around + 1, self.ends[around + 1]))
            by_reference = tokens[after] == "as" and "&" in tokens[after:self.pairs[around]]
            return READ if self.begins[value] == around + 1 and not by_reference else UNKNOWN
        if value != use or tokens[use - 1] not in ("(", ",", ":", "...") or tokens[after] not in (",", ")"):
            return READ
        if called == "array_push" and tokens[around - 2] not in _MEMBER and self.places[use] == 0 and self._is_php(called) and self._arguments(around):
            return min((self._level(*part) for part in self._arguments(around)[1:]), default=READ)
        return READ if self._only_reads(around, self.places[use]) else UNKNOWN

    def _only_reads(self, opening: int, place: int) -> bool:
        """Whether a call can't write to a name that it's given in this place."""
        called, last = self.tokens[opening - 1], self.tokens[opening - 2]
        if last not in _MEMBER and (called in _LOOKS | _NO_CALL or not re.match(rf"{_LETTER}|[$()\]}},:'\"]", called)):
            return True
        if called in self.written:
            return False
        if last not in _MEMBER:
            return bool(self._plain_functions(called)) or called in _MADE_OF and called not in self.imported or bool(_RUNS_PLAIN.match(called))
        here = self.starts.get(self.within[opening]) if self.tokens[opening - 3] in ("$this", "self", "static") else None
        return (any(here and function.holder == here.holder for function in self.functions.get(called, ()))
                or place == 0 and bool(_RUNS.match(called)))

    def _parameter(self, use: int) -> int:
        """A number, which PHP itself makes sure of, or what the calls pass when they're all in this file: those of a private method."""
        function, place, start = self.parameters[use]
        kinds = set(self.tokens[start:use]) - {"?", "|", "null", "...", *_MODIFIERS}
        if kinds and kinds <= {"int", "float", "bool"}:
            return FIXED
        if (not function or not function.private or self.classes.get(function.holder) not in ("class", "enum") or function.name.startswith("__")
                or "..." in self.tokens[start:use] or self.dynamic or function.name in self.named):
            return UNKNOWN
        default = self._level(use + 2, self.ends[self.begins[use]]) if self.tokens[use + 1] == "=" else FIXED
        return min(default, self._apart(self._given, function.name, place))

    @_once
    def _given(self, function: str, place: int) -> int:
        """What the calls of a method pass in one place."""
        calls = [self._arguments(call + 1) for call in self.calls.get(function, ()) if self.tokens[call - 1] in _MEMBER]
        if not calls or None in calls:
            return UNKNOWN
        return min((self._level(*given[place]) for given in calls if place < len(given)), default=FIXED)


def _whole(level: int) -> int:
    """For what takes a value apart."""
    return level if level == FIXED else UNKNOWN
