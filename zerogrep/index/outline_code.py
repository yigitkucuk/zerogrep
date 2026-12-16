"""Definition lines of non-Python source, by language family.

Python gets an exact outline from its syntax tree (see skeleton.py). Every other language is read with regular
expressions: approximate by design, but it has to name what a reader would look for - Go methods with
receivers, JavaScript/TypeScript arrow functions and class methods, Java/Kotlin/C# methods, C/C++ function
definitions - because the skeleton sweep ranks files on nothing but these lines.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

# Words a keyword-less pattern (a C function, a Java or JavaScript method) must not mistake for a name.
_NOT_NAMES = frozenset("""if else for while switch catch return do try finally new throw typeof await yield case
default sizeof defined elif with function foreach when match loop until unless using lock fixed assert delete
super this constructor""".split())  # noqa: SIM905

_GENERIC = re.compile(
    r"^\s*(?:export\s+|public\s+|private\s+|protected\s+|static\s+|async\s+|pub(?:\([a-z]+\))?\s+|final\s+|abstract\s+)*"
    r"(?:def|class|function|func|fn|struct|enum|interface|type|impl|trait|module|object|protocol|extension)\s+"
    r"([A-Za-z_$][\w$]*)")
_GO = (
    re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"),
    re.compile(r"^type\s+([A-Za-z_]\w*)\b"),
)
_RUST = (
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:default\s+|const\s+|async\s+|unsafe\s+|extern\s+\"[^\"]*\"\s+)*"
               r"fn\s+([A-Za-z_]\w*)"),
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|mod|type|union)\s+([A-Za-z_]\w*)"),
    re.compile(r"^\s*(?:unsafe\s+)?impl(?:<[^{]*?>)?\s+(?:[\w:<>,\s'&]+?\s+for\s+)?([A-Za-z_][\w:]*)"),
    re.compile(r"^\s*macro_rules!\s+([A-Za-z_]\w*)"),
)
_JS = (
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"),
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?"
               r"(?:class|interface|enum|namespace)\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^=]*>)?\s*="),
    re.compile(r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*"
               r"(?:async\s+)?(?:function\b|\(|[A-Za-z_$][\w$]*\s*=>|<)"),
    re.compile(r"^\s{1,8}(?:(?:public|private|protected|static|async|readonly|override|get|set)\s+)*\*?"
               r"([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\([^)]*\)\s*(?::\s*[^{;]+)?\{\s*$"),
    re.compile(r"^(?:module\.)?exports\.([A-Za-z_$][\w$]*)\s*="),
)
_JVM = (
    re.compile(r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|sealed|open|data|partial)\s+)*"
               r"(?:class|interface|enum|record|object|struct|trait|protocol|extension)\s+([A-Za-z_]\w*)"),
    # A method with a modifier. The return type may be generic with spaces in it: `Map<String, Integer> counts()`.
    re.compile(r"^\s*(?:(?:public|private|protected|internal|static|final|abstract|synchronized|override|native|"
               r"default|virtual|async|suspend|inline|open)\s+)+(?:<[^>]+>\s+)?"
               r"(?:[\w.?]+(?:<[^()]*>)?(?:\[\])*\s+)?([A-Za-z_]\w*)\s*\([^;]*$"),
    re.compile(r"^\s*(?:(?:public|private|protected|internal|override|open|suspend|inline)\s+)*"
               r"(?:fun|func|def|function)\s+(?:<[^>]+>\s+)?(?:[\w.]+\.)?([A-Za-z_]\w*)"),
    # A method with no modifier (package-private Java, an interface member): `void testFoo() {`. It needs a type,
    # a name and the opening brace on the line, and the "type" must not be a statement keyword.
    re.compile(r"^\s+(?!(?:return|new|throw|else|case|await|yield|do|try)\b)[\w.?]+(?:<[^()]*>)?(?:\[\])*\s+"
               r"([A-Za-z_]\w*)\s*\([^;{}]*\)[^;{}]*\{\s*$"),
)
_C = (
    # A function definition at column 0; the body may follow on the same line: `static int add(int a) { ... }`.
    re.compile(r"^(?:[A-Za-z_][\w\s*&:<>,~\[\]]*?[\s*&])?([A-Za-z_~][\w:~]*)\s*\([^;{}]*\)?\s*"
               r"(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?(?:\{(?:.*\})?)?\s*$"),
    re.compile(r"^(?:typedef\s+)?(?:struct|class|enum|union|namespace)\s+([A-Za-z_]\w*)"),
    re.compile(r"^#\s*define\s+([A-Za-z_]\w*)\("),
)
_FAMILY: dict[str, tuple[re.Pattern[str], ...]] = {
    ".go": _GO, ".rs": _RUST,
    ".js": _JS, ".jsx": _JS, ".mjs": _JS, ".cjs": _JS, ".ts": _JS, ".tsx": _JS, ".vue": _JS, ".svelte": _JS,
    ".java": _JVM, ".kt": _JVM, ".cs": _JVM, ".scala": _JVM, ".swift": _JVM, ".php": _JVM,
    ".c": _C, ".h": _C, ".cc": _C, ".cpp": _C, ".hpp": _C, ".m": _C,
}
_BARE = frozenset({_JS[4], _JVM[1], _JVM[3], _C[0]})  # the patterns with no keyword in front of the name
MAX_LINE = 400


def definitions(path: str, lines: list[str]) -> list[tuple[int, str, str]]:
    """(1-based line, name, the line itself) for every definition found, in file order."""
    family = _FAMILY.get(PurePosixPath(path).suffix.lower(), ())
    out: list[tuple[int, str, str]] = []
    for i, line in enumerate(lines, 1):
        if len(line) >= MAX_LINE or not line.strip():
            continue
        for pattern in (*family, _GENERIC):
            m = pattern.match(line)
            if m and not (pattern in _BARE and m.group(1) in _NOT_NAMES):
                out.append((i, m.group(1), line.strip()))
                break
    return out
