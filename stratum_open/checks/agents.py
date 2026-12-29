"""Text aimed at the AI tools that read a repo rather than at people: changes
to the files that steer coding agents, and characters a reviewer can't see.

Both are ways to get instructions past a human reviewer. An agent file says
what an assistant should do whenever it works in this repo; invisible
characters can hide such instructions (or reorder code, "Trojan Source")
inside a line that looks harmless.
"""

from __future__ import annotations

import re
import unicodedata

from stratum_open.diff import FileDiff
from stratum_open.findings import Finding
from stratum_open.policy import matches_any
from stratum_open.util import count, in_code

# What an agent loads by itself from a checkout. A `skills/` folder or a plugin
# manifest (`.claude-plugin/`, `.agents/plugins/`) anywhere else is left out: as
# a rule it reaches an agent only once it's installed, and a repo that publishes
# skills or plugins changes one in most of its PRs.
AGENT_FILES = (
    "**/AGENTS.md", "**/AGENTS.override.md", "**/AGENTS.local.md", "**/CLAUDE.md", "**/CLAUDE.local.md", "**/GEMINI.md",
    "**/.cursorrules", "**/.cursor/rules/**", "**/.windsurfrules", "**/.windsurf/**",
    "**/.clinerules", "**/.clinerules/**", "**/.roomodes", "**/.roo/**",
    "**/.aider.conf.yml", "**/.mcp.json", "**/.vscode/mcp.json",
    "**/.claude/**", "**/.continue/**", "**/.gemini/**",
    "**/.agents/skills/**", "**/.codex/**", "**/.devin/**", "**/.grok/**", "**/.cline/skills/**",
    "**/.cursor/skills/**", "**/.cursor/agents/**", "**/.cursor/hooks/**", "**/.cursor/BUGBOT.md",
    "**/.cursor/*.json",  # not the whole folder: people share plans in `.cursor/plans/`
    "**/.opencode/**", "**/opencode.json", "**/opencode.jsonc",
    ".github/copilot-instructions.md", ".github/instructions/**", ".github/prompts/**",
    ".github/skills/**", ".github/agents/*.md", ".github/copilot/settings*.json", ".github/mcp.json", ".github/lsp.json",
    ".github/hooks/*.json",  # only these: the folder often holds the project's git hooks
)


def check_instruction_files(files: list[FileDiff]) -> list[Finding]:
    findings = []
    for file in files:
        changed = [path for path in (file.path, file.old_path) if path and instruction_file(path)]
        if not changed:
            continue
        findings.append(Finding(
            title="Coding-agent instructions changed",
            detail=(
                f"{in_code(changed[0])} tells AI coding tools (Copilot, Claude Code, Cursor and others) how to work in "
                "this repo, and they follow it without asking. A change here can make every later "
                "AI-assisted change run commands, add dependencies or skip checks, so a maintainer should read it."
            ),
            severity="high",
            category="security",
            path=file.path,
            suggestion="Read the whole change as instructions to an assistant: what would it do differently now?",
            source="check",
            rule="agents/instructions",
            confidence=1.0,
            needs_human=True,
        ))
    return findings


# Matched without regard to case: on macOS and Windows `agents.md` is the
# same file, and some tools look for either spelling.
_AGENT_PATTERNS = tuple(pattern.lower() for pattern in AGENT_FILES)


def instruction_file(path: str) -> bool:
    return matches_any(path.lower(), _AGENT_PATTERNS)


# ── invisible characters ─────────────────────────────────────────────────

_BIDI = set(range(0x202A, 0x202F)) | set(range(0x2066, 0x206A))
# Git and GitHub end a line only at "\n". Python also ends one at a carriage return, JavaScript there and at U+2028 and
# U+2029, and C# and YAML at U+0085 too, so what looks like the rest of a comment can be code that runs.
_LINE_ENDS = {0x0D: "CARRIAGE RETURN", 0x85: "NEXT LINE", 0x2028: "LINE SEPARATOR", 0x2029: "PARAGRAPH SEPARATOR"}
_ZERO_WIDTH = {0x200B, 0x200C, 0x200D}
_SELECTORS = set(range(0xFE00, 0xFE10)) | set(range(0xE0100, 0xE01F0))  # each picks how the character before it looks
_BLANK = {0x2060, 0x115F, 0x1160, 0x3164, 0xFFA0}  # the word joiner, and Hangul letters that show nothing and can name a variable
_BOM = 0xFEFF
_TAGS = range(0xE0000, 0xE0080)
# A black flag, then `gbeng`, `gbsct` or `gbwls` in tag characters: England's, Scotland's and Wales's.
_FLAGS = re.compile(
    "(\U0001f3f4)\U000e0067\U000e0062(?:\U000e0065\U000e006e\U000e0067|\U000e0073\U000e0063\U000e0074|\U000e0077\U000e006c\U000e0073)\U000e007f")
_IN_CODE = re.compile(r"\s*=|[()\[;]|\.[A-Za-z_]")  # what follows a name in code
_PER_FILE = 3  # findings per file; the last one lists the remaining lines


def check_hidden_unicode(files: list[FileDiff]) -> list[Finding]:
    findings = []
    for file in files:
        hits = [(number, found) for number, text in file.added() if (found := hidden_characters(text, number == 1))]
        for index, (number, found) in enumerate(hits[:_PER_FILE]):
            detail = (
                f"Line {number} has characters that don't show up in a review: {_describe(found)}. They can make "
                "code run differently from how it reads, or hide instructions that an AI tool will still follow."
            )
            rest = hits[_PER_FILE:]
            if index == _PER_FILE - 1 and rest:
                more = ", ".join(str(n) for n, _ in rest[:10]) + (", …" if len(rest) > 10 else "")
                detail += f" {len(rest)} more added lines in this file have them too (lines {more})."
            findings.append(Finding(
                title="Hidden Unicode characters",
                detail=detail,
                severity="high",
                category="security",
                path=file.path,
                line_start=number,
                line_end=number,
                suggestion="Remove them unless they're needed in this text (for example joiners inside emoji or some scripts).",
                source="check",
                rule="unicode/hidden",
                confidence=0.95,
                needs_human=True,
            ))
    return findings


def hidden_characters(text: str, first_line: bool = False) -> list[str]:
    """The invisible characters in a line, in order. A single zero-width
    joiner or space between two non-ASCII characters is left out: emoji
    sequences and scripts like Persian and the Indic ones need it there. So is
    one variation selector after such a character (an emoji, say), or in a keycap,
    and the tag characters that make three flags."""
    found = []
    text = _FLAGS.sub(r"\1", text)
    for index, char in enumerate(text):
        code = ord(char)
        if code == _BOM:
            if not (first_line and index == 0):
                found.append(char)
        elif code in _BIDI or code in _LINE_ENDS or code in _BLANK or code in _TAGS:
            found.append(char)
        elif code in _ZERO_WIDTH or code in _SELECTORS:
            before = text[index - 1] if index else " "
            after = text[index + 1] if index + 1 < len(text) else " "
            if code in _SELECTORS:
                needed = after == "\u20e3" or not before.isascii() and ord(before) not in _SELECTORS
            else:
                # From Arabic to Sinhala a joiner can also shape the last letter of a word. In a name it makes another name.
                ends_word = (code != 0x200B and "\u0600" <= before <= "\u0dff" and unicodedata.category(before)[0] in "LM"
                             and not _IN_CODE.match(text, index + 1))
                needed = not (before.isascii() or after.isascii() and not ends_word or ord(after) in _ZERO_WIDTH)
            if not needed or ord(before) in _ZERO_WIDTH:
                found.append(char)
    return found


def _describe(found: list[str]) -> str:
    tags = sum(1 for char in found if ord(char) in _TAGS)
    selectors = sum(1 for char in found if ord(char) in _SELECTORS)
    names = []
    for char in dict.fromkeys(char for char in found if ord(char) not in _TAGS and ord(char) not in _SELECTORS):
        names.append(f"U+{ord(char):04X} {_LINE_ENDS.get(ord(char)) or unicodedata.name(char, '')}".strip())
    if tags:
        names.append(f"{count(tags, 'Unicode tag character')} (U+E0000–U+E007F), which can spell out hidden text")
    if selectors:
        names.append(f"{count(selectors, 'variation selector')} (U+FE00–U+FE0F, U+E0100–U+E01EF), which can spell out hidden text")
    return ", ".join(names)
