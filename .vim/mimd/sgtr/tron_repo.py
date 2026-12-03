#!/usr/bin/env python
"""
singletron's workspace: ONE git folder, any language. It breaks files into SYMBOLS (functions, classes, methods,
sections) so the team reads and rewrites one symbol at a time and the small model's context stays small — the old
single-file Python pipeline (mkast/microtasker/merge) generalised:

  outline   Python by its own ast; other languages by per-language patterns + block ends (braces, indentation,
            `end`, headings, make recipes)
  read      a symbol or a line range, numbered
  replace   a whole symbol (or a line range) with new code, re-indented to where it sits
  edit      exact old → new text (one match; a whitespace-loose match as a fallback)
  insert    code after a symbol / a line / at the end
  write     a new file (or a rewrite of a small one)
Every change is checked right after it is written (python ast, json, yaml, toml, bash -n, node --check, gofmt -e,
luac -p, ruby -c, else bracket balance) and undone when the check fails.

Shell: python tron_repo.py outline <file> | map [root] | langs [root]

sgtr's copy (~/echo-home/.vim/mimd/sgtr): the original stays in ~/echo-home/workstation/lmstudio/singletron. Added
here: run_live (a command on a pseudo-terminal: its output streamed line by line, the user's input fed to it, <C-c>,
password prompts noticed) with LiveCmd, and log_files.
"""
import ast
import codecs
import collections
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import textwrap
import threading
import time
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import yaml

HOME_DIR = ".singletron"

try:  # a pseudo-terminal for the commands the team runs (not on Windows: pipes there)
    if os.name == "nt":
        raise ImportError("no pty on Windows")
    import fcntl as _fcntl
    import pty as _pty
    import termios as _termios
    _SCTTY = getattr(_termios, "TIOCSCTTY", None)
    _ioctl = _fcntl.ioctl
except ImportError:
    _pty = _fcntl = _termios = None
    _SCTTY, _ioctl = None, None


def _ctty():
    """In the child, before exec (start_new_session made it a session leader): the pty on fd 0 becomes its controlling
    terminal, so sudo, ssh and getpass prompt there. Only an ioctl: nothing that takes a lock."""
    if _SCTTY is not None:
        try:
            _ioctl(0, _SCTTY, 0)
        except OSError:
            pass


# ---------------------------------------------------------------- terminal output as plain lines
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[PX^_][^\x1b]*(?:\x1b\\)?|"
                   r"\x1b[@-Z\\-_]|\x1b[ -/][@-~]")
_CTRL = re.compile(r"[\x00-\x07\x0b\x0c\x0e-\x1f\x7f]")


def plain_line(s: str) -> str:
    """One terminal line as it would look: escapes dropped, a carriage return rewrites the line (progress bars),
    backspace erases, tabs expanded."""
    s = _ANSI.sub("", s).rstrip("\r")
    if "\r" in s:
        s = s.rsplit("\r", 1)[1]
    if "\b" in s:
        out: List[str] = []
        for ch in s:
            if ch == "\b":
                if out:
                    out.pop()
            else:
                out.append(ch)
        s = "".join(out)
    return _CTRL.sub("", s).expandtabs(8)


class LiveCmd:
    """A command the team runs: the TUI feeds its input (lines, EOF), interrupts or kills it, and reads whether it
    seems to wait for input (a prompt with no newline, then silence) or for a secret (the terminal stopped echoing)."""
    _ids = 0
    _ids_lock = threading.Lock()

    def __init__(self, cmd: str, kind: str = "run", timeout: int = 120):
        with LiveCmd._ids_lock:
            LiveCmd._ids += 1
            self.id = LiveCmd._ids
        self.cmd, self.kind, self.timeout = cmd, kind, timeout
        self.n: Optional[int] = None  # the objective it runs for
        self.started = time.time()
        self.inq: "collections.deque" = collections.deque()  # str: a line · None: end of input
        self.ints = 0                 # <C-c> pressed (1: SIGINT · 2: SIGTERM)
        self.killed = False
        self.waiting = False
        self.secret = False
        self.pty = False

    def feed(self, text: str):
        self.inq.append(text)

    def eof(self):
        self.inq.append(None)

    def interrupt(self):
        self.ints += 1

    def kill(self):
        self.killed = True

    def info(self) -> dict:
        return {"id": self.id, "cmd": self.cmd, "kind": self.kind, "o": self.n, "since": int(self.started),
                "waiting": self.waiting, "secret": self.secret, "pty": self.pty}



def clip(s, n: int) -> str:
    s = "" if s is None else str(s)
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


def clip_mid(s: str, n: int) -> str:
    """Keep the head and (more of) the tail: errors and test summaries are at the end."""
    s = s or ""
    if len(s) <= n:
        return s
    head = n // 3
    tail = n - head - 40
    cut = s.count("\n", head, len(s) - tail)
    return s[:head] + f"\n…({cut} lines cut)…\n" + s[-tail:]


class RepoError(Exception):
    pass


# ---------------------------------------------------------------- languages
EXT = {
    ".py": "python", ".pyw": "python", ".pyi": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".go": "go", ".rs": "rust", ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp",
    ".hh": "cpp", ".hxx": "cpp", ".java": "java", ".kt": "kotlin", ".kts": "kotlin", ".cs": "csharp",
    ".scala": "scala", ".swift": "swift", ".php": "php", ".dart": "dart", ".m": "objc", ".mm": "objc",
    ".sh": "shell", ".bash": "shell", ".zsh": "shell", ".lua": "lua", ".rb": "ruby", ".vim": "vim",
    ".md": "markdown", ".markdown": "markdown", ".rst": "text", ".txt": "text",
    ".yml": "yaml", ".yaml": "yaml", ".json": "json", ".toml": "toml", ".ini": "ini", ".cfg": "ini",
    ".css": "css", ".scss": "css", ".less": "css", ".html": "html", ".htm": "html", ".xml": "xml",
    ".sql": "sql", ".mk": "make", ".cmake": "cmake", ".gradle": "groovy", ".groovy": "groovy",
    ".r": "r", ".jl": "julia", ".ex": "elixir", ".exs": "elixir", ".erl": "erlang", ".hs": "haskell",
    ".ml": "ocaml", ".zig": "zig", ".nim": "nim", ".pl": "perl", ".pm": "perl", ".ps1": "powershell",
    ".proto": "proto", ".tf": "hcl", ".hcl": "hcl", ".nix": "nix", ".vue": "vue", ".svelte": "svelte",
}
NAMES = {"makefile": "make", "gnumakefile": "make", "dockerfile": "docker", "cmakelists.txt": "cmake",
         "rakefile": "ruby", "gemfile": "ruby", "vimrc": "vim", ".vimrc": "vim", "justfile": "make"}
BINARY_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz", ".tgz", ".xz", ".bz2", ".7z",
              ".so", ".dylib", ".dll", ".exe", ".bin", ".o", ".a", ".class", ".jar", ".pyc", ".woff", ".woff2",
              ".ttf", ".otf", ".mp3", ".mp4", ".mov", ".wav", ".gguf", ".safetensors", ".db", ".sqlite", ".heic"}


def lang_of(path: str, head: str = "") -> str:
    base = os.path.basename(path).lower()
    if base in NAMES:
        return NAMES[base]
    ext = os.path.splitext(base)[1]
    if ext in EXT:
        return EXT[ext]
    if ext in BINARY_EXT:
        return "binary"
    first = head.split("\n", 1)[0] if head else ""
    if first.startswith("#!"):
        for key, lang in (("python", "python"), ("node", "javascript"), ("bash", "shell"), ("/sh", "shell"),
                          ("zsh", "shell"), ("ruby", "ruby"), ("lua", "lua"), ("perl", "perl")):
            if key in first:
                return lang
    if base.startswith("vimpage_"):
        return "vim"
    return "text"


# ---------------------------------------------------------------- symbols
@dataclass
class Sym:
    name: str
    kind: str
    start: int      # 1-based, first line (decorators included)
    end: int        # 1-based, last line
    sig: str
    depth: int = 0

    def span(self) -> str:
        return f"{self.start}-{self.end}" if self.end != self.start else str(self.start)


CONTAINERS = {"class", "struct", "impl", "trait", "interface", "module", "namespace", "object", "enum", "extension"}

_JS_MODS = r"(?:(?:public|private|protected|static|async|readonly|override|abstract|get|set)\s+)*"
_C_SKIP = r"(?!\s*(?:if|for|while|switch|return|else|do|case|sizeof|catch|new|delete|throw)\b)"

# (regex, kind); the name is the group "n" (Go's receiver type is group "r", Rust's impl target "f")
PATTERNS: Dict[str, List[Tuple[str, str]]] = {
    "python": [(r"^\s*(?:async\s+)?def\s+(?P<n>\w+)", "function"), (r"^\s*class\s+(?P<n>\w+)", "class")],
    "javascript": [
        (r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(?P<n>[\w$]+)\s*\(", "function"),
        (r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(?P<n>[\w$]+)", "class"),
        (r"^\s*(?:export\s+)?(?:const|let|var)\s+(?P<n>[\w$]+)\s*(?::[^=]+)?=\s*(?:async\s+)?"
         r"(?:function\b|\([^)]*\)\s*(?::\s*[^=]+)?=>|[\w$]+\s*=>)", "function"),
        (r"^\s*(?:export\s+)?(?:declare\s+)?(?:interface|enum|namespace)\s+(?P<n>[\w$]+)", "interface"),
        (r"^\s*(?:export\s+)?(?:declare\s+)?type\s+(?P<n>[\w$]+)\s*(?:<[^>]*>)?\s*=", "type"),
        (r"^\s+" + _JS_MODS + r"(?P<n>(?!(?:if|for|while|switch|catch|return|function|else|do|try)\b)[\w$#]+)"
         r"\s*(?:<[^>]*>)?\([^;]*\)\s*(?::\s*[^{;]+)?\{\s*$", "method"),
    ],
    "go": [(r"^func\s+(?:\((?P<r>[^)]*)\)\s*)?(?P<n>\w+)", "function"),
           (r"^type\s+(?P<n>\w+)\s+(?:struct|interface)\b", "struct"), (r"^type\s+(?P<n>\w+)\s+", "type")],
    "rust": [
        (r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?(?:extern\s+\"[^\"]*\"\s+)?"
         r"fn\s+(?P<n>\w+)", "function"),
        (r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|union)\s+(?P<n>\w+)", "struct"),
        (r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?trait\s+(?P<n>\w+)", "trait"),
        (r"^\s*(?:unsafe\s+)?impl(?:<[^>]*>)?\s+(?P<n>[\w:<>, &']+?)(?:\s+for\s+(?P<f>[\w:<>, &']+?))?\s*"
         r"(?:where\b.*)?\{?\s*$", "impl"),
        (r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+(?P<n>\w+)\s*\{", "module"),
        (r"^\s*macro_rules!\s*(?P<n>\w+)", "macro"),
    ],
    "c": [(r"^\s*(?:typedef\s+)?(?:struct|enum|union)\s+(?P<n>\w+)[^;]*$", "struct"),
          (r"^" + _C_SKIP + r"(?:[\w\*&]+[\s\*&]+)+(?P<n>\w+)\s*\([^;]*$", "function")],
    "cpp": [(r"^\s*(?:template\s*<[^>]*>\s*)?(?:class|struct|union|enum(?:\s+class)?)\s+(?P<n>\w+)[^;]*$", "class"),
            (r"^\s*namespace\s+(?P<n>[\w:]+)\s*\{?\s*$", "namespace"),
            (r"^" + _C_SKIP + r"(?:[\w\*&:<>,~]+[\s\*&]+)+(?P<n>[\w:~]+)\s*\([^;]*$", "function")],
    "java": [(r"^\s*(?:(?:public|private|protected|abstract|final|static|sealed|non-sealed|strictfp)\s+)*"
              r"(?:class|interface|enum|record|@interface)\s+(?P<n>\w+)", "class"),
             (r"^\s+(?:(?:public|private|protected|static|final|abstract|synchronized|native|default)\s+)*"
              r"(?:<[^>]+>\s+)?" + _C_SKIP + r"[\w<>\[\],\.\?\s]+\s+(?P<n>\w+)\s*\([^;]*$", "method")],
    "csharp": [(r"^\s*(?:(?:public|private|protected|internal|abstract|sealed|static|partial|readonly)\s+)*"
                r"(?:class|interface|enum|record|struct)\s+(?P<n>\w+)", "class"),
               (r"^\s*namespace\s+(?P<n>[\w\.]+)", "namespace"),
               (r"^\s+(?:(?:public|private|protected|internal|static|virtual|override|abstract|async|sealed|extern|"
                r"new)\s+)+" + _C_SKIP + r"[\w<>\[\],\.\?\s]+\s+(?P<n>\w+)\s*\([^;]*$", "method")],
    "kotlin": [(r"^\s*(?:\w+\s+)*(?:class|interface|object|enum\s+class)\s+(?P<n>\w+)", "class"),
               (r"^\s*(?:\w+\s+)*fun\s+(?:<[^>]*>\s*)?(?P<n>[\w\.]+)\s*\(", "function")],
    "scala": [(r"^\s*(?:\w+\s+)*(?:class|object|trait)\s+(?P<n>\w+)", "class"),
              (r"^\s*(?:\w+\s+)*def\s+(?P<n>\w+)", "function")],
    "swift": [(r"^\s*(?:\w+\s+)*(?:class|struct|enum|protocol|extension|actor)\s+(?P<n>\w+)", "class"),
              (r"^\s*(?:\w+\s+)*func\s+(?P<n>\w+)", "function")],
    "php": [(r"^\s*(?:(?:abstract|final)\s+)?(?:class|interface|trait|enum)\s+(?P<n>\w+)", "class"),
            (r"^\s*(?:(?:public|private|protected|static|abstract|final)\s+)*function\s+(?P<n>\w+)", "function")],
    "dart": [(r"^\s*(?:abstract\s+)?(?:class|mixin|enum|extension)\s+(?P<n>\w+)", "class"),
             (r"^\s*" + _C_SKIP + r"(?:[\w<>\?,]+\s+)+(?P<n>\w+)\s*\([^;]*\)\s*(?:async\s*)?\{\s*$", "function")],
    "shell": [(r"^\s*function\s+(?P<n>[\w\-\.:]+)", "function"),
              (r"^\s*(?P<n>[\w\-\.:]+)\s*\(\)\s*\{?", "function")],
    "lua": [(r"^\s*(?:local\s+)?function\s+(?P<n>[\w\.:]+)\s*\(", "function"),
            (r"^\s*(?:local\s+)?(?P<n>[\w\.]+)\s*=\s*function\s*\(", "function")],
    "ruby": [(r"^\s*(?:class|module)\s+(?P<n>[\w:]+)", "class"),
             (r"^\s*def\s+(?:self\.)?(?P<n>[\w\?!=\[\]]+)", "function")],
    "vim": [(r"^\s*fu(?:n|nc|nct|ncti|nctio|nction)?!?\s+(?P<n>[\w:#\.<>]+)", "function")],
    "elixir": [(r"^\s*defmodule\s+(?P<n>[\w\.]+)", "module"), (r"^\s*defp?\s+(?P<n>[\w\?!]+)", "function")],
    "julia": [(r"^\s*(?:mutable\s+)?struct\s+(?P<n>\w+)", "struct"), (r"^\s*function\s+(?P<n>[\w\.!]+)", "function"),
              (r"^\s*module\s+(?P<n>\w+)", "module")],
    "make": [(r"^(?P<n>[\w\-\.\/\$\(\)%]+(?:\s+[\w\-\.\/\$\(\)%]+)*)\s*::?(?!=)", "target")],
    "markdown": [(r"^(?P<h>#{1,6})\s+(?P<n>.+?)\s*#*\s*$", "section")],
    "yaml": [(r"^(?P<n>[\w\-\.\"'/]+)\s*:(?:\s|$)", "key")],
    "toml": [(r"^\s*\[\[?(?P<n>[^\]]+)\]\]?", "table")],
    "ini": [(r"^\s*\[(?P<n>[^\]]+)\]", "section")],
    "css": [(r"^(?P<n>[^\s{}@/][^{;]*?)\s*\{\s*$", "rule"), (r"^(?P<n>@[\w\-]+[^{;]*?)\s*\{\s*$", "rule")],
    "sql": [(r"(?i)^\s*create\s+(?:or\s+replace\s+)?(?:temp\w*\s+)?(?:table|view|function|procedure|index|trigger|"
             r"type|schema)\s+(?:if\s+not\s+exists\s+)?(?P<n>[\w\.\"`]+)", "create")],
    "groovy": [(r"^\s*(?:\w+\s+)*(?:class|interface)\s+(?P<n>\w+)", "class"),
               (r"^\s*(?:\w+\s+)*def\s+(?P<n>\w+)\s*\(", "function")],
}
PATTERNS["typescript"] = PATTERNS["javascript"]
PATTERNS["objc"] = PATTERNS["c"]
PATTERNS["vue"] = PATTERNS["svelte"] = PATTERNS["javascript"]

BRACE = {"javascript", "typescript", "go", "rust", "c", "cpp", "java", "csharp", "kotlin", "scala", "swift",
         "php", "dart", "shell", "objc", "css", "groovy", "vue", "svelte"}
END_KW = {"lua", "ruby", "elixir", "julia"}
QUOTES = {  # string literals dropped before counting brackets
    "default": [r'"(?:\\.|[^"\\])*"', r"'(?:\\.|[^'\\])'"],
    "js": [r'"(?:\\.|[^"\\])*"', r"'(?:\\.|[^'\\])*'", r"`(?:\\.|[^`\\])*`"],
    "shell": [r'"(?:\\.|[^"\\])*"', r"'[^']*'"],
}
LINE_COMMENT = {"shell": r"(^|\s)#.*$", "default": r"//.*$"}


def _strip_code(line: str, lang: str) -> str:
    fam = "js" if lang in ("javascript", "typescript", "php", "dart", "vue", "svelte", "go") else \
        "shell" if lang == "shell" else "default"
    for q in QUOTES[fam]:
        line = re.sub(q, '""', line)
    line = re.sub(r"/\*.*?\*/", " ", line)
    if lang == "shell":
        line = re.sub(LINE_COMMENT["shell"], " ", line)
    elif lang != "css":
        line = re.sub(LINE_COMMENT["default"], " ", line)
    return line


def _indent(s: str) -> int:
    return len(s) - len(s.lstrip(" \t").replace("\t", "    ")) if s.strip() else 10 ** 6


def _brace_end(lines: List[str], i: int, lang: str) -> int:
    depth, opened = 0, False
    in_block_comment = False
    for j in range(i, min(len(lines), i + 20000)):
        s = lines[j]
        if in_block_comment:
            if "*/" not in s:
                continue
            s = s.split("*/", 1)[1]
            in_block_comment = False
        s = _strip_code(s, lang)
        if "/*" in s and lang not in ("shell",):
            s, in_block_comment = s.split("/*", 1)[0], True
        for ch in s:
            if ch == "{":
                depth += 1
                opened = True
            elif ch == "}":
                depth -= 1
                if opened and depth <= 0:
                    return j
        if not opened:
            t = s.strip()
            if t.endswith(";") or (j > i + 4):
                return j if t.endswith(";") else i
    return len(lines) - 1


def _indent_end(lines: List[str], i: int) -> int:
    base = _indent(lines[i])
    last = i
    for j in range(i + 1, len(lines)):
        if not lines[j].strip():
            continue
        if _indent(lines[j]) <= base:
            break
        last = j
    return last


def _end_kw_end(lines: List[str], i: int) -> int:
    first = _strip_code(lines[i], "default")
    if re.search(r"\bend\b\s*[\)\],;]*\s*$", first) and not first.strip().startswith(("end",)):
        return i  # a one-liner
    base = _indent(lines[i])
    for j in range(i + 1, len(lines)):
        t = lines[j].strip()
        if _indent(lines[j]) == base and re.match(r"^end\b", t):
            return j
        if t and _indent(lines[j]) < base:
            return j - 1
    return len(lines) - 1


def _vim_end(lines: List[str], i: int) -> int:
    for j in range(i + 1, len(lines)):
        if re.match(r"^\s*endf(u|un|unc|unct|uncti|unctio|unction)?\b", lines[j]):
            return j
    return len(lines) - 1


def _make_end(lines: List[str], i: int) -> int:
    last = i
    for j in range(i + 1, len(lines)):
        if lines[j].startswith("\t"):
            last = j
        elif lines[j].strip() == "" or lines[j].lstrip().startswith("#"):
            continue
        else:
            break
    return last


def _trim_blank(lines: List[str], start: int, end: int) -> int:
    while end > start and not lines[end].strip():
        end -= 1
    return end


def py_symbols(text: str) -> List[Sym]:
    tree = ast.parse(text)
    src = text.splitlines()
    out: List[Sym] = []

    def visit(body, prefix: str, depth: int):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start = min([d.lineno for d in node.decorator_list] + [node.lineno])
                name = prefix + node.name
                kind = "class" if isinstance(node, ast.ClassDef) else ("method" if prefix else "function")
                sig = src[node.lineno - 1].strip() if node.lineno - 1 < len(src) else node.name
                out.append(Sym(name, kind, start, node.end_lineno or node.lineno, sig, depth))
                visit(node.body, name + ".", depth + 1)

    visit(tree.body, "", 0)
    return out


def regex_symbols(text: str, lang: str) -> List[Sym]:
    pats = [(re.compile(p), k) for p, k in PATTERNS.get(lang, [])]
    if not pats:
        return []
    lines = text.split("\n")
    found: List[Tuple[int, str, str, re.Match]] = []
    in_block_comment = False
    for i, line in enumerate(lines):
        if lang in BRACE:  # skip lines inside /* */ comments
            if in_block_comment:
                if "*/" in line:
                    in_block_comment = False
                continue
            if line.lstrip().startswith("/*") and "*/" not in line:
                in_block_comment = True
                continue
            if line.lstrip().startswith(("//", "*")):
                continue
        if lang in ("shell", "python", "ruby", "yaml", "toml", "ini", "make", "elixir", "julia") and \
                line.lstrip().startswith("#") and lang != "markdown":
            continue
        for rx, kind in pats:
            m = rx.match(line)
            if m:
                found.append((i, kind, m.group("n"), m))
                break
    syms: List[Sym] = []
    for idx, (i, kind, name, m) in enumerate(found):
        if lang == "markdown":
            level = len(m.group("h"))
            end = len(lines) - 1
            for i2, _, _, m2 in found[idx + 1:]:
                if len(m2.group("h")) <= level:
                    end = i2 - 1
                    break
            depth = level - 1
        elif lang in BRACE:
            end = _brace_end(lines, i, lang)
            depth = 0
        elif lang in END_KW:
            end = _end_kw_end(lines, i)
            depth = 0
        elif lang == "vim":
            end = _vim_end(lines, i)
            depth = 0
        elif lang == "make":
            end = _make_end(lines, i)
            depth = 0
        elif lang in ("python", "yaml"):
            end = _indent_end(lines, i)
            depth = 0
        else:  # toml, ini, sql, …: up to the next one
            end = (found[idx + 1][0] - 1) if idx + 1 < len(found) else len(lines) - 1
            depth = 0
        end = _trim_blank(lines, i, max(i, end))
        gd = m.groupdict()
        if lang == "go" and gd.get("r"):
            recv = gd["r"].split()[-1].lstrip("*") if gd["r"].split() else ""
            recv = re.sub(r"\[.*\]", "", recv)
            if recv:
                name, kind = f"{recv}.{name}", "method"
        if lang == "rust" and kind == "impl":
            name = (f"{gd['n'].strip()} for {gd['f'].strip()}" if gd.get("f") else gd["n"].strip())
        syms.append(Sym(name.strip(), kind, i + 1, end + 1, line_sig(lines[i]), depth))
    # nesting: a symbol inside a container gets the container's name in front (Class.method)
    syms.sort(key=lambda s: (s.start, -s.end))
    stack: List[Sym] = []
    for s in syms:
        while stack and stack[-1].end < s.start:
            stack.pop()
        if lang != "markdown":
            s.depth = len(stack)
            parent = next((p for p in reversed(stack) if p.kind in CONTAINERS), None)
            if parent and "." not in s.name and parent.end >= s.end:
                pname = parent.name.split(" for ")[-1] if parent.kind == "impl" else parent.name
                s.name = f"{pname}.{s.name}"
                if s.kind == "function":
                    s.kind = "method"
        stack.append(s)
    return syms


def line_sig(line: str) -> str:
    return clip(line.strip().rstrip("{").rstrip(), 110)


# ---------------------------------------------------------------- checks
def _balanced(text: str, lang: str) -> bool:
    pairs = {")": "(", "]": "[", "}": "{"}
    st = []
    in_bc = False
    for line in text.split("\n"):
        if in_bc:
            if "*/" not in line:
                continue
            line = line.split("*/", 1)[1]
            in_bc = False
        s = _strip_code(line, lang)
        if "/*" in s and lang != "shell":
            s, in_bc = s.split("/*", 1)[0], True
        for ch in s:
            if ch in "([{":
                st.append(ch)
            elif ch in ")]}":
                if not st or st[-1] != pairs[ch]:
                    return False
                st.pop()
    return not st


def _tool_check(argv: List[str], text: str, suffix: str) -> str:
    """Run a checker on a temporary copy (node judges a .js by package.json and misses errors in ES modules)."""
    import tempfile
    d = tempfile.mkdtemp(prefix="tron-check-")
    f = os.path.join(d, "check" + suffix)
    try:
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(text)
        p = subprocess.run(argv + [f], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    finally:
        shutil.rmtree(d, ignore_errors=True)
    if p.returncode != 0:
        msg = (p.stderr or p.stdout).replace(os.path.realpath(f), "<file>").replace(f, "<file>")
        return clip(msg.strip(), 900) or f"{argv[0]} failed"
    return ""


CHECKERS = {"shell": (["bash", "-n"], "bash -n"), "go": (["gofmt", "-e", "-l"], "gofmt"),
            "lua": (["luac", "-p"], "luac -p"), "ruby": (["ruby", "-c"], "ruby -c"),
            "javascript": (["node", "--check"], "node --check")}


def check_text(path: str, text: str, lang: str, before: Optional[str] = None) -> Tuple[str, str]:
    """(error or "", what checked). A tool's error that `before` had too is not the change's fault."""
    try:
        if lang == "python":
            compile(text, path, "exec", dont_inherit=True)
            return "", "python"
        if lang == "json":
            json.loads(text)
            return "", "json"
        if lang == "yaml":
            list(yaml.safe_load_all(text))
            return "", "yaml"
        if lang == "toml":
            import tomllib
            tomllib.loads(text)
            return "", "toml"
    except SyntaxError as e:
        return f"SyntaxError: {e.msg} (line {e.lineno}{', col ' + str(e.offset) if e.offset else ''})" + \
               (f"\n  {e.text.rstrip()}" if e.text else ""), lang
    except Exception as e:
        return f"{type(e).__name__}: {clip(str(e), 600)}", lang
    what = "none"
    tool = CHECKERS.get(lang)
    if lang == "javascript" and not path.endswith((".js", ".mjs", ".cjs")):
        tool = None  # jsx / ts: node cannot check them; brackets below
    if tool and shutil.which(tool[0][0]):
        argv, what = tool
        suffix = os.path.splitext(path)[1] or ".txt"
        if lang == "javascript":
            esm = re.search(r"^\s*(import\s|import\(|export\s)", text, re.M)
            suffix = ".mjs" if esm or path.endswith(".mjs") else ".cjs"
        err = _tool_check(argv, text, suffix)
        if err:
            if before is not None and _tool_check(argv, before, suffix):
                what += " (failing before the change too: not judged)"
            else:
                return err, what
    if lang in BRACE:
        if not _balanced(text, lang) and (before is None or _balanced(before, lang)):
            return "unbalanced brackets ( ) [ ] { } after the change", (what + " + brackets").replace("none + ", "")
        what = (what + " + brackets").replace("none + ", "")
    return "", what


# ---------------------------------------------------------------- shell safety
SAFE_CMDS = {"ls", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "find", "pwd", "echo", "which",
             "tree", "file", "stat", "du", "sort", "uniq", "cut", "diff", "cmp", "basename", "dirname", "realpath",
             "date", "true", "printf", "nl", "tr", "column", "env", "uname", "git", "readlink", "test", "["}
GIT_RO = {"status", "diff", "log", "show", "ls-files", "grep", "branch", "rev-parse", "blame", "describe",
          "shortlog", "ls-tree", "cat-file", "remote", "tag", "reflog", "whatchanged", "config"}
SECRET_FILE = re.compile(r"(^id_[a-z0-9]+(\.pub)?$|\.pem$|\.key$|\.p12$|\.pfx$|^\.env(\..*)?$|^\.netrc$|"
                         r"credentials|secrets?\.(ya?ml|json|toml)$)", re.I)


def is_safe(cmd: str) -> bool:
    """Read-only commands run without asking: every piece of the pipeline is a known read-only command."""
    if re.search(r"`|\$\(|<\(|>\(", cmd):
        return False
    s = re.sub(r"\d?>\s*/dev/null|2>&1", " ", cmd)
    if re.search(r"[<>]", s):
        return False
    for seg in re.split(r"\|\||&&|[|;&\n]", s):
        try:
            toks = shlex.split(seg)
        except ValueError:
            return False
        while toks and re.match(r"^\w+=", toks[0]):
            toks.pop(0)
        if not toks:
            continue
        c = os.path.basename(toks[0])
        if c not in SAFE_CMDS:
            return False
        args = toks[1:]
        if c == "find" and any(t in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls")
                               for t in args):
            return False
        if c == "env" and any(not re.match(r"^\w+=", t) and not t.startswith("-") for t in args):
            return False
        if c == "git":
            sub = next((t for t in args if not t.startswith("-")), "")
            if sub not in GIT_RO:
                return False
            if sub == "config" and not any(t in ("--get", "--list", "-l", "--get-all") for t in args):
                return False
            if sub in ("branch", "tag", "remote") and any(t in ("-d", "-D", "-m", "-M", "--delete", "add", "remove",
                                                                  "rm", "rename", "set-url", "-f") for t in args):
                return False
    return True


# ---------------------------------------------------------------- the repo
class Repo:
    def __init__(self, path: str):
        p = os.path.abspath(os.path.expanduser(path or "."))
        if os.path.isfile(p):
            p = os.path.dirname(p)
        rc, out = self._git_at(p, "rev-parse", "--show-toplevel")
        if rc != 0:
            raise RepoError(f"{p} is not inside a git repository (singletron works in one git folder: "
                            f"`git init` it first)")
        self.root = os.path.realpath(out.strip())
        self.name = os.path.basename(self.root)
        self._outline_cache: Dict[str, Tuple[float, int, List[Sym], str]] = {}

    # ----- git
    @staticmethod
    def _git_at(cwd: str, *args, timeout: int = 60) -> Tuple[int, str]:
        try:
            p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout,
                               stdin=subprocess.DEVNULL, env={**os.environ, "GIT_PAGER": "cat", "PAGER": "cat",
                                                              "GIT_TERMINAL_PROMPT": "0"})
            return p.returncode, (p.stdout if p.returncode == 0 else (p.stderr or p.stdout))
        except (OSError, subprocess.TimeoutExpired) as e:
            return 1, str(e)

    def git(self, *args, timeout: int = 60) -> Tuple[int, str]:
        return self._git_at(self.root, *args, timeout=timeout)

    def head(self) -> str:
        rc, out = self.git("rev-parse", "--short=7", "HEAD")
        return out.strip() if rc == 0 else ""

    def branch(self) -> str:
        rc, out = self.git("rev-parse", "--abbrev-ref", "HEAD")
        return out.strip() if rc == 0 else "?"

    def dirty(self) -> Dict[str, str]:
        """path → porcelain status (' M', '??', …), the .singletron home left out."""
        rc, out = self.git("status", "--porcelain", "-uall")
        res = {}
        if rc != 0:
            return res
        for line in out.splitlines():
            if len(line) < 4:
                continue
            st, path = line[:2], line[3:]
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            path = path.strip('"')
            if path.startswith(HOME_DIR + "/"):
                continue
            res[path] = st
        return res

    def log(self, n: int = 5, since: str = "") -> List[str]:
        args = ["log", f"-{n}", "--format=%h %s"]
        if since:
            args.append(f"{since}..HEAD")
        rc, out = self.git(*args)
        return out.strip().splitlines() if rc == 0 and out.strip() else []

    def exclude_home(self):
        """.singletron/ stays out of git without touching the repo's .gitignore (.git/info/exclude is local)."""
        rc, gd = self.git("rev-parse", "--git-dir")
        if rc != 0:
            return
        gd = gd.strip()
        path = os.path.join(gd if os.path.isabs(gd) else os.path.join(self.root, gd), "info", "exclude")
        line = f"/{HOME_DIR}/"
        try:
            cur = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
            if line not in cur.split("\n"):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(("" if cur.endswith("\n") or not cur else "\n") + line + "\n")
        except OSError:
            pass

    def commit(self, paths: List[str], message: str) -> Tuple[bool, str]:
        paths = [p for p in paths if p]
        if not paths:
            return False, "nothing to commit"
        rc, out = self.git("add", "-A", "--", *paths)
        if rc != 0:
            return False, "git add: " + clip(out.strip(), 300)
        rc, out = self.git("diff", "--cached", "--quiet", "--", *paths)
        if rc == 0:
            return False, "no change to commit"
        rc, out = self.git("commit", "-q", "-m", message, "--", *paths, timeout=120)
        if rc != 0:
            return False, "git commit: " + clip(out.strip(), 400)
        return True, self.head()

    # ----- files
    def files(self) -> List[str]:
        rc, out = self.git("ls-files", "-co", "--exclude-standard")
        if rc != 0:
            return []
        seen, res = set(), []
        for p in out.splitlines():
            if p and p not in seen and not p.startswith(HOME_DIR + "/") and os.path.isfile(os.path.join(self.root, p)):
                seen.add(p)
                res.append(p)
        return res

    def rel(self, path: str) -> str:
        return os.path.relpath(self.resolve(path, must_exist=False), self.root)

    def resolve(self, path: str, must_exist: bool = True) -> str:
        if not path or not str(path).strip():
            raise RepoError("no path given")
        p = str(path).strip()
        if p.startswith("~"):
            p = os.path.expanduser(p)
        full = os.path.realpath(p if os.path.isabs(p) else os.path.join(self.root, p))
        if full != self.root and not full.startswith(self.root + os.sep):
            raise RepoError(f"{path}: outside the repository ({self.root}) — singletron works only inside it")
        rel = os.path.relpath(full, self.root)
        top = rel.split(os.sep, 1)[0]
        if top in (".git", HOME_DIR):
            raise RepoError(f"{rel}: singletron does not touch {top}/")
        if SECRET_FILE.search(os.path.basename(full)):
            raise RepoError(f"{rel}: looks like a secret; not read or written")
        if must_exist and not os.path.exists(full):
            near = self.near(path)
            raise RepoError(f"{rel}: no such file" + (f" (did you mean: {', '.join(near)}?)" if near else ""))
        return full

    def near(self, path: str, k: int = 4) -> List[str]:
        base = os.path.basename(str(path)).lower()
        files = self.files()
        hits = [f for f in files if os.path.basename(f).lower() == base]
        if not hits:
            stem = os.path.splitext(base)[0]
            hits = [f for f in files if stem and stem in os.path.basename(f).lower()]
        return hits[:k]

    def text(self, full: str) -> str:
        with open(full, "rb") as f:
            data = f.read()
        if b"\0" in data[:8000]:
            raise RepoError(f"{os.path.relpath(full, self.root)}: a binary file")
        return data.decode("utf-8", errors="replace")

    def lang(self, path: str) -> str:
        full = os.path.join(self.root, path) if not os.path.isabs(path) else path
        head = ""
        if not os.path.splitext(full)[1]:
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    head = f.read(200)
            except OSError:
                pass
        return lang_of(full, head)

    def langs(self, files: Optional[List[str]] = None) -> Counter:
        c = Counter()
        for f in files if files is not None else self.files():
            lg = lang_of(f)
            if lg not in ("text", "binary"):
                c[lg] += 1
        return c

    def lines_of(self, path: str) -> int:
        try:
            with open(os.path.join(self.root, path), "rb") as f:
                return sum(1 for _ in f)
        except OSError:
            return 0

    # ----- outline
    def outline(self, path: str) -> Tuple[List[Sym], str]:
        """(symbols, how): how = "ast" | "patterns" | "patterns (python did not parse: …)" | "none" """
        full = self.resolve(path)
        st = os.stat(full)
        key = full
        hit = self._outline_cache.get(key)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            return hit[2], hit[3]
        text = self.text(full)
        lang = self.lang(full)
        how = "patterns"
        if lang == "python":
            try:
                syms, how = py_symbols(text), "ast"
            except SyntaxError as e:
                syms, how = regex_symbols(text, lang), f"patterns (python did not parse: line {e.lineno})"
        else:
            syms = regex_symbols(text, lang)
            if not PATTERNS.get(lang):
                how = "none"
        self._outline_cache[key] = (st.st_mtime, st.st_size, syms, how)
        return syms, how

    def outline_text(self, path: str, limit: int = 4000) -> str:
        full = self.resolve(path)
        rel = os.path.relpath(full, self.root)
        syms, how = self.outline(rel)
        n = self.lines_of(rel)
        head = f"{rel} · {self.lang(full)} · {n} lines · outline by {how}"
        if not syms:
            return head + "\n (no symbols found: read it by lines, e.g. \"lines\": \"1-80\")"
        rows = [f" {'  ' * min(s.depth, 4)}{s.kind} {s.name}  {s.span()}" +
                (f"  · {s.sig}" if s.sig and s.kind not in ("section", "key", "table") else "") for s in syms]
        return clip(head + "\n" + "\n".join(rows), limit)

    def find_sym(self, path: str, name: str) -> Sym:
        syms, _ = self.outline(path)
        name = str(name).strip()
        for test in (lambda s: s.name == name, lambda s: s.name.lower() == name.lower(),
                     lambda s: s.name.split(".")[-1] == name.split(".")[-1] and "." not in name,
                     lambda s: s.name.endswith("." + name)):
            hits = [s for s in syms if test(s)]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                raise RepoError(f"{name}: {len(hits)} symbols match in {path} — "
                                f"{', '.join(f'{s.name} ({s.span()})' for s in hits[:6])}; give the full name or lines")
        # a small model often names a symbol by its first line of code: find the symbol that starts there
        want = name.split("\n")[0].strip().rstrip("{:").strip()
        if len(want) >= 6 and not re.fullmatch(r"[\w.$#]+", want):
            src = self.text(self.resolve(path)).split("\n")
            rows = [i + 1 for i, ln in enumerate(src) if ln.strip().rstrip("{:").strip() == want]
            hits = [s for s in syms if any(s.start <= r <= min(s.end, s.start + 4) for r in rows)]
            if len(rows) == 1 and hits:
                return max(hits, key=lambda s: s.start)  # the innermost symbol starting at that line
        names = [s.name for s in syms]
        close = [n for n in names if name.lower().split(".")[-1] in n.lower()][:8]
        raise RepoError(f"{name}: no such symbol in {path}" + (f" (close: {', '.join(close)})" if close else
                                                               f" (outline it first: {len(names)} symbols)"))

    # ----- read
    @staticmethod
    def parse_lines(spec, total: int) -> Tuple[int, int]:
        s = str(spec).strip().replace(" ", "")
        m = re.match(r"^(\d+)(?:[-:,](\d+|end|\$))?$", s)
        if not m:
            raise RepoError(f"lines {spec!r}: give \"a-b\" (1-based, inclusive)")
        a = int(m.group(1))
        b = total if m.group(2) in ("end", "$") else int(m.group(2) or a)
        a, b = max(1, a), min(total, max(a, b))
        if a > total:
            raise RepoError(f"lines {spec}: the file has {total} lines")
        return a, b

    def read(self, path: str, symbol: str = "", lines="", limit: int = 6000) -> str:
        full = self.resolve(path)
        if os.path.isdir(full):
            return self.list_dir(path)
        rel = os.path.relpath(full, self.root)
        text = self.text(full)
        src = text.split("\n")
        if text.endswith("\n"):
            src = src[:-1]
        total = len(src)
        if symbol:
            s = self.find_sym(rel, symbol)
            a, b, label = s.start, s.end, f"{s.kind} {s.name}"
        elif lines:
            a, b = self.parse_lines(lines, total)
            label = f"lines {a}-{b}"
        else:
            if len(text) > limit:
                return (self.outline_text(rel, limit // 2) + f"\n\n{rel} is big ({total} lines): read a symbol "
                        f"(\"symbol\": \"name\") or a range (\"lines\": \"a-b\").\n" +
                        self._numbered(src, 1, min(total, 40), limit // 2))
            a, b, label = 1, max(1, total), "whole file"
        body = self._numbered(src, a, b, limit)
        return f"{rel} · {label} · lines {a}-{b} of {total}\n{body}"

    @staticmethod
    def _numbered(src: List[str], a: int, b: int, limit: int) -> str:
        w = len(str(b))
        out, size = [], 0
        for i in range(a, b + 1):
            row = f"{i:>{w}}| {src[i - 1] if i - 1 < len(src) else ''}"
            size += len(row) + 1
            if size > limit:
                out.append(f"…(cut at line {i - 1}: read \"lines\": \"{i}-{b}\" for the rest)")
                break
            out.append(row)
        return "\n".join(out)

    def list_dir(self, path: str = "", limit: int = 3000) -> str:
        files = self.files()
        pre = self.rel(path).rstrip("/") + "/" if path and self.rel(path) != "." else ""
        inside = [f for f in files if f.startswith(pre)]
        if not inside:
            return f"{pre or '.'}: no tracked files there"
        rows = [f"{f[len(pre):]}  ({lang_of(f)}, {self.lines_of(f)} lines)" for f in inside[:300]]
        more = f"\n…{len(inside) - 300} more" if len(inside) > 300 else ""
        return clip(f"{pre or './'} · {len(inside)} files\n" + "\n".join(rows) + more, limit)

    # ----- change
    def _apply(self, full: str, new_text: str, before: str, what: str) -> str:
        lang = self.lang(full)
        with open(full, "w", encoding="utf-8", newline="") as f:
            f.write(new_text)
        err, checked = check_text(full, new_text, lang, before)
        if err:
            with open(full, "w", encoding="utf-8", newline="") as f:
                f.write(before)
            raise RepoError(f"{what} — UNDONE, the {checked} check failed:\n{err}")
        self._outline_cache.pop(full, None)
        return checked

    @staticmethod
    def _reindent(code: str, indent: str) -> str:
        code = code.replace("\r\n", "\n").strip("\n")
        code = textwrap.dedent(code)
        if not indent:
            return code
        return "\n".join((indent + ln) if ln.strip() else "" for ln in code.split("\n"))

    @staticmethod
    def _strip_fence(code: str) -> str:
        m = re.match(r"^\s*```[\w+\-.]*\s*\n(.*?)\n\s*```\s*$", code or "", re.S)
        return m.group(1) if m else (code or "")

    def replace(self, path: str, code: str, symbol: str = "", lines="") -> Tuple[str, str]:
        """→ (message, rel path)"""
        full = self.resolve(path)
        rel = os.path.relpath(full, self.root)
        before = self.text(full)
        src = before.split("\n")
        code = self._strip_fence(code)
        if symbol:
            s = self.find_sym(rel, symbol)
            a, b, label = s.start, s.end, f"{s.kind} {s.name}"
        elif lines:
            total = len(src) - (1 if before.endswith("\n") else 0)
            a, b = self.parse_lines(lines, total)
            label = f"lines {a}-{b}"
        else:
            raise RepoError("replace needs \"symbol\" (from outline) or \"lines\": \"a-b\"")
        first = src[a - 1]
        indent = first[: len(first) - len(first.lstrip(" \t"))]
        new_block = self._reindent(code, indent).split("\n") if code.strip() else []
        new_src = src[: a - 1] + new_block + src[b:]
        new_text = "\n".join(new_src)
        if new_text == before:
            return f"{rel}: {label} unchanged (the new code is the same)", rel
        checked = self._apply(full, new_text, before, f"replace {label} in {rel}")
        nb = len(new_block)
        span = f"{a}-{a + nb - 1}" if nb else "removed"
        return f"replaced {label} in {rel}: lines {a}-{b} → {span} ({nb - (b - a + 1):+d} lines) · check: {checked}", rel

    def edit(self, path: str, old: str, new: str) -> Tuple[str, str]:
        full = self.resolve(path)
        rel = os.path.relpath(full, self.root)
        before = self.text(full)
        if not old:
            raise RepoError("edit needs \"old\" (exact text now in the file) and \"new\"")
        n = before.count(old)
        if n == 1:
            new_text = before.replace(old, new, 1)
            at = before[: before.index(old)].count("\n") + 1
        elif n > 1:
            raise RepoError(f"\"old\" occurs {n} times in {rel}: include more surrounding lines so it is unique")
        else:  # loose: each line compared without its leading/trailing whitespace
            src = before.split("\n")
            want = [ln.strip() for ln in old.strip("\n").split("\n")]
            k = len(want)
            hits = [i for i in range(len(src) - k + 1) if [ln.strip() for ln in src[i:i + k]] == want]
            if len(hits) != 1:
                raise RepoError(f"\"old\" not found in {rel}" + (f" ({len(hits)} loose matches)" if hits else "") +
                                ": read the lines and copy them exactly, or replace the symbol")
            i = hits[0]
            first = src[i]
            indent = first[: len(first) - len(first.lstrip(" \t"))]
            new_lines = self._reindent(new, indent).split("\n") if new.strip() else []
            new_text = "\n".join(src[:i] + new_lines + src[i + k:])
            at = i + 1
        if new_text == before:
            return f"{rel}: no change", rel
        checked = self._apply(full, new_text, before, f"edit in {rel}")
        return f"edited {rel} at line {at} · check: {checked}", rel

    def insert(self, path: str, code: str, after: str = "end") -> Tuple[str, str]:
        full = self.resolve(path)
        rel = os.path.relpath(full, self.root)
        before = self.text(full)
        src = before.split("\n")
        trailing = before.endswith("\n")
        if trailing:
            src = src[:-1]
        code = self._strip_fence(code)
        a = str(after or "end").strip()
        indent = ""
        if a.lower() in ("end", "bottom", "eof", "$"):
            at, label = len(src), "the end"
        elif a.lower() in ("start", "top", "begin", "0"):
            at, label = 0, "the top"
        elif re.match(r"^(line\s*)?\d+$", a, re.I):
            at = min(len(src), int(re.sub(r"\D", "", a)))
            label = f"line {at}"
        else:
            try:
                s = self.find_sym(rel, a)
                at, label = s.end, f"{s.kind} {s.name}"
                first = src[s.start - 1]
                indent = first[: len(first) - len(first.lstrip(" \t"))]
            except RepoError:  # "after" a line of text that is no symbol: right after that line
                want = a.split("\n")[0].strip()
                rows = [i for i, ln in enumerate(src) if ln.strip() == want] if want else []
                if len(rows) != 1:
                    raise
                at, label = rows[0] + 1, f"line {rows[0] + 1}"
        block = self._reindent(code, indent).split("\n")
        sep = [""] if (at > 0 and src[at - 1].strip() and block and block[0].strip()) else []
        after_sep = [""] if (at < len(src) and src[at].strip() if at < len(src) else False) else []
        new_src = src[:at] + sep + block + after_sep + src[at:]
        new_text = "\n".join(new_src) + ("\n" if trailing or not before else "")
        checked = self._apply(full, new_text, before, f"insert after {label} in {rel}")
        first_line = at + len(sep) + 1
        return f"inserted {len(block)} lines after {label} in {rel} (now lines {first_line}-" \
               f"{first_line + len(block) - 1}) · check: {checked}", rel

    def write(self, path: str, content: str, max_rewrite: int = 150) -> Tuple[str, str]:
        full = self.resolve(path, must_exist=False)
        rel = os.path.relpath(full, self.root)
        content = self._strip_fence(content)
        if content and not content.endswith("\n"):
            content += "\n"
        if os.path.isdir(full):
            raise RepoError(f"{rel} is a folder")
        if os.path.exists(full):
            before = self.text(full)
            n = before.count("\n")
            if n > max_rewrite:
                raise RepoError(f"{rel} exists with {n} lines: change it by symbol (replace / edit / insert); "
                                f"write only creates files or rewrites small ones (≤ {max_rewrite} lines)")
            checked = self._apply(full, content, before, f"rewrite of {rel}")
            return f"rewrote {rel} ({n} → {content.count(chr(10))} lines) · check: {checked}", rel
        os.makedirs(os.path.dirname(full), exist_ok=True)
        lang = lang_of(full, content[:200])
        with open(full, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        err, checked = check_text(full, content, lang, None)
        if err:
            os.remove(full)
            raise RepoError(f"new file {rel} — NOT written, the {checked} check failed:\n{err}")
        if content.startswith("#!"):
            os.chmod(full, 0o755)
        return f"created {rel} ({content.count(chr(10))} lines, {lang}) · check: {checked}", rel

    # ----- search / run
    def grep(self, pattern: str, path: str = "", limit: int = 60) -> str:
        if not pattern:
            raise RepoError("grep needs \"pattern\"")
        args = ["grep", "-n", "-I", "-E", "--untracked", "-e", pattern]
        if path:
            args += ["--", self.rel(path)]
        rc, out = self.git(*args)
        if rc == 1 and not out.strip():
            return f"no match for /{pattern}/" + (f" in {path}" if path else "")
        if rc not in (0, 1):
            raise RepoError("grep: " + clip(out.strip(), 300))
        rows = [r for r in out.splitlines() if not r.startswith(HOME_DIR + "/")]
        more = f"\n…{len(rows) - limit} more matches: narrow the pattern or the path" if len(rows) > limit else ""
        return "\n".join(clip(r, 220) for r in rows[:limit]) + more

    def run(self, cmd: str, timeout: int = 120) -> Tuple[int, str, float]:
        import time
        t0 = time.time()
        env = {**os.environ, "GIT_PAGER": "cat", "PAGER": "cat", "GIT_TERMINAL_PROMPT": "0", "CI": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "NO_COLOR": "1", "TERM": "dumb"}
        try:
            p = subprocess.run(cmd, shell=True, cwd=self.root, capture_output=True, text=True, timeout=timeout,
                               stdin=subprocess.DEVNULL, env=env, errors="replace", executable="/bin/bash")
            out = (p.stdout or "") + (("\n" if p.stdout else "") + p.stderr if p.stderr else "")
            return p.returncode, out.strip(), time.time() - t0
        except subprocess.TimeoutExpired as e:
            out = ((e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or ""))
            return 124, (out + f"\n(timed out after {timeout}s)").strip(), time.time() - t0

    def run_live(self, cmd: str, timeout: int = 120, ctl: Optional["LiveCmd"] = None, sink=None,
                 flush_every: float = 0.08) -> Tuple[int, str, float, str]:
        """run, on a pseudo-terminal (pipes on Windows). sink(event) gets the output as it comes:
        {"op": "open", "pty"} · {"op": "out", "lines": [complete lines], "part": the line being written or None} ·
        {"op": "state"} (ctl.waiting / ctl.secret changed) · {"op": "close", "rc", "secs", "note"}.
        ctl carries the user's input lines, end of input, <C-c> (a second one terminates) and kill; input pushes the
        timeout back. Returns (rc, the output for the LLM, seconds, note: "" · timeout · interrupted · killed)."""
        ctl = ctl or LiveCmd(cmd, "run", timeout)
        sink = sink or (lambda ev: None)
        env = {**os.environ, "GIT_PAGER": "cat", "PAGER": "cat", "GIT_TERMINAL_PROMPT": "0", "CI": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "120", "LINES": "40",
               "PYTHONUNBUFFERED": "1"}
        t0 = time.time()
        chunks: "collections.deque" = collections.deque()
        master = None
        if _pty is not None:
            master, slave = _pty.openpty()
            try:
                _fcntl.ioctl(slave, _termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
            except OSError:
                pass
            try:
                p = subprocess.Popen(cmd, shell=True, cwd=self.root, stdin=slave, stdout=slave, stderr=slave, env=env,
                                     executable="/bin/bash", start_new_session=True, preexec_fn=_ctty, close_fds=True)
            except Exception:
                os.close(master)
                raise
            finally:
                os.close(slave)
            ctl.pty = True

            def reader():
                while True:
                    try:
                        b = os.read(master, 65536)
                    except OSError:  # EIO once the command and its children closed the terminal
                        break
                    if not b:
                        break
                    chunks.append(b)
        else:
            p = subprocess.Popen(cmd, shell=True, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env, bufsize=0,
                                 **({"executable": "/bin/bash"} if os.name != "nt" else {}))

            def reader():
                while True:
                    try:
                        b = p.stdout.read1(65536) if hasattr(p.stdout, "read1") else p.stdout.read(4096)
                    except (OSError, ValueError):
                        break
                    if not b:
                        break
                    chunks.append(b)

        rt = threading.Thread(target=reader, daemon=True, name="tron-cmd-out")
        rt.start()
        sink({"op": "open", "pty": ctl.pty})
        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        head: List[str] = []
        tail: "collections.deque" = collections.deque(maxlen=1500)
        dropped = 0
        pending: List[str] = []
        cur = ""                      # the line being written (no newline yet)
        last_out = last_flush = time.time()
        last_part = None
        deadline = t0 + timeout
        note, exited_at, ints_sent = "", None, 0
        term_at = kill_at = None

        def keep(line: str):
            nonlocal dropped
            if len(head) < 1500:
                head.append(line)
                return
            if len(tail) == tail.maxlen:
                dropped += 1
            tail.append(line)

        def take(data: bytes, final: bool = False):
            nonlocal cur
            text = dec.decode(data, final=final)
            if not text:
                return False
            parts = (cur + text).replace("\r\n", "\n").split("\n")
            cur = parts.pop()
            for ln in parts:
                ln = plain_line(ln)
                pending.append(ln)
                keep(ln)
            return True

        def state(waiting: bool, secret: bool):
            if waiting != ctl.waiting or secret != ctl.secret:
                ctl.waiting, ctl.secret = waiting, secret
                sink({"op": "state"})

        def group(sig) -> None:
            try:
                if os.name != "nt":
                    os.killpg(p.pid, sig)
                elif sig == signal.SIGINT:
                    p.terminate()
                else:
                    p.kill()
            except (OSError, ProcessLookupError):
                pass

        while True:
            got = False
            while chunks:
                got = take(chunks.popleft()) or got
            now = time.time()
            if got:
                last_out = now
                state(False, False)
            while ctl.inq:  # the user's input
                item = ctl.inq.popleft()
                deadline = max(deadline, now + min(timeout, 300))
                state(False, False)
                try:
                    if item is None:
                        if master is not None:
                            os.write(master, b"\x04")
                        elif p.stdin:
                            p.stdin.close()
                    else:
                        data = (item + "\n").encode("utf-8", "replace")
                        if master is not None:
                            os.write(master, data)  # the terminal echoes it (not a password)
                        elif p.stdin:
                            p.stdin.write(data)
                            p.stdin.flush()
                            pending.append(item)  # no terminal to echo it
                            keep(item)
                except (OSError, ValueError):
                    pass
            if exited_at is None:
                if ctl.ints > ints_sent:  # <C-c>: SIGINT; a second one, or 5 s later: SIGTERM
                    ints_sent = ctl.ints
                    note = note or "interrupted"
                    if ints_sent == 1:
                        group(signal.SIGINT)
                        term_at = now + 5
                    else:
                        term_at = now
                if ctl.killed and note != "killed":
                    note = "killed"
                    term_at = now
                if now > deadline and note != "timeout":
                    note = "timeout"
                    term_at = now
                    deadline = float("inf")
                if term_at is not None and now >= term_at:
                    group(signal.SIGTERM)
                    term_at, kill_at = None, now + 3
                if kill_at is not None and now >= kill_at:
                    group(getattr(signal, "SIGKILL", signal.SIGTERM))
                    kill_at = None
                # waiting for input: a prompt (a line with no newline), then nothing for a while
                if cur and now - last_out > 0.4 and not ctl.inq:
                    secret = False
                    if master is not None:
                        try:
                            secret = not (_termios.tcgetattr(master)[3] & _termios.ECHO)
                        except Exception:  # noqa: BLE001
                            secret = False
                    state(True, secret)
            part = plain_line(cur) if cur else None
            if (pending or part != last_part) and (now - last_flush >= flush_every or len(pending) > 200):
                sink({"op": "out", "lines": pending, "part": part})
                pending, last_part, last_flush = [], part, now
            if exited_at is None and p.poll() is not None:
                exited_at = now
            if exited_at is not None and (not rt.is_alive() or now - exited_at > 1.0):
                break  # (a child left in the background may hold the terminal open: 1 s for the rest)
            time.sleep(0.03 if got else 0.05)
        if master is not None:
            try:
                os.close(master)
            except OSError:
                pass
        rt.join(0.5)
        while chunks:
            take(chunks.popleft())
        take(b"", final=True)
        if cur.strip():
            ln = plain_line(cur)
            pending.append(ln)
            keep(ln)
        rc = p.returncode if p.returncode is not None else -1
        if note == "timeout":
            rc = 124
        elif note == "interrupted" and rc < 0:
            rc = 128 - rc  # killed by SIGINT/SIGTERM: 130 / 143, as a shell says
        state(False, False)
        secs = time.time() - t0
        sink({"op": "out", "lines": pending, "part": None})
        sink({"op": "close", "rc": rc, "secs": round(secs, 2), "note": note})
        lines = head + ([f"…({dropped} lines not kept)"] if dropped else []) + list(tail)
        out = "\n".join(lines).strip()
        out += {"timeout": f"\n(timed out after {timeout}s)", "interrupted": "\n(interrupted by the user: <C-c>)",
                "killed": "\n(killed)"}.get(note, "")
        return rc, out.strip(), secs, note

    def log_files(self, since: str, paths: List[str], n: int = 12) -> List[Tuple[str, str, List[str]]]:
        """Commits after `since` (up to HEAD) that changed any of paths: (sha, subject, [paths it changed])."""
        if not since or not paths:
            return []
        rc, out = self.git("log", f"-{n}", "--format=%x01%h%x09%s", "--name-only", f"{since}..HEAD", "--",
                           *paths[:60], timeout=20)
        if rc != 0:
            return []
        rows = []
        for block in out.split("\x01")[1:]:
            lines = [x for x in block.split("\n") if x.strip()]
            if not lines:
                continue
            sha, _, subj = lines[0].partition("\t")
            rows.append((sha.strip(), subj.strip(), [x.strip() for x in lines[1:]]))
        return rows

    def diff(self, path: str = "", stat: bool = False, limit: int = 5000) -> str:
        args = ["diff", "--no-color"] + (["--stat"] if stat else ["-U2"])
        if path:
            args += ["--", self.rel(path)]
        rc, out = self.git(*args)
        un = [p for p, st in self.dirty().items() if st == "??" and (not path or p.startswith(self.rel(path)))]
        extra = ("\nnew (untracked) files: " + ", ".join(un[:20])) if un else ""
        if not out.strip() and not extra:
            return "no changes against the last commit"
        return clip_mid(out.strip(), limit) + extra

    # ----- tests
    def guess_tests(self) -> List[str]:
        r = self.root
        has = lambda *p: os.path.exists(os.path.join(r, *p))  # noqa: E731
        files = self.files()
        out = []
        if has("Makefile") or has("makefile"):
            try:
                mk = open(os.path.join(r, "Makefile" if has("Makefile") else "makefile"), encoding="utf-8",
                          errors="replace").read()
                if re.search(r"^test\s*:", mk, re.M):
                    out.append("make test")
            except OSError:
                pass
        if has("package.json"):
            try:
                pj = json.load(open(os.path.join(r, "package.json")))
                t = (pj.get("scripts") or {}).get("test", "")
                if t and "no test specified" not in t:
                    out.append("npm test --silent")
            except Exception:
                pass
        if has("Cargo.toml"):
            out.append("cargo test -q")
        if has("go.mod"):
            out.append("go test ./...")
        py_tests = [f for f in files if re.search(r"(^|/)(test_[^/]*\.py|[^/]*_test\.py)$", f)]
        if py_tests or has("pytest.ini") or has("conftest.py"):
            if self._has_module("pytest"):  # the pytest of this python
                out.append("python -m pytest -q -x")
            elif shutil.which("pytest"):  # a pytest of another python on PATH
                out.append("pytest -q -x")
            else:
                out.append("python -m unittest discover -q" + (" -s tests" if has("tests") else ""))
        if has("Gemfile") and has("Rakefile"):
            out.append("bundle exec rake test")
        if any(f.endswith(".bats") for f in files):
            out.append("bats " + os.path.dirname(next(f for f in files if f.endswith(".bats"))) or ".")
        return out

    @staticmethod
    def _has_module(name: str) -> bool:
        import importlib.util
        return importlib.util.find_spec(name) is not None

    # ----- the map the team works from
    def map_text(self, focus: List[str], summaries: Dict[str, str], limit: int = 6000) -> str:
        files = self.files()
        langs = self.langs(files)
        head = (f"{self.root} · git {self.branch()} @{self.head() or 'no commits'} · {len(files)} files · " +
                ", ".join(f"{k} {v}" for k, v in langs.most_common(6)))
        parts = [head]
        focus = [f for f in dict.fromkeys(focus) if f in set(files)]
        if focus:
            rows = []
            for f in focus[:8]:
                row = f" {f} ({self.lang(f)}, {self.lines_of(f)} lines)"
                if summaries.get(f):
                    row += f" — {clip(summaries[f], 140)}"
                try:
                    syms, _ = self.outline(f)
                except RepoError:
                    syms = []
                top = [s for s in syms if s.depth <= 1][:40]
                if top:
                    row += "\n    " + " · ".join(f"{s.name} {s.span()}" for s in top)
                rows.append(row)
            parts.append("focus:\n" + "\n".join(rows))
        rest = [f for f in files if f not in focus]
        if len(rest) <= 120:
            rows = []
            for f in rest:
                lg = lang_of(f)
                s = f" {f}" + (f" ({lg})" if lg not in ("text",) else "")
                if summaries.get(f):
                    s += f" — {clip(summaries[f], 90)}"
                rows.append(s)
            parts.append("files:\n" + "\n".join(rows))
        else:
            dirs = Counter(f.split("/", 1)[0] + ("/" if "/" in f else "") for f in rest)
            parts.append("folders (files): " + " · ".join(f"{d} {n}" for d, n in dirs.most_common(60)) +
                         "\n (list a folder with {\"action\":\"files\",\"dir\":\"…\"})")
        return clip("\n".join(parts), limit)


def main(argv=None):
    a = argv if argv is not None else sys.argv[1:]
    if len(a) >= 2 and a[0] == "outline":
        r = Repo(a[1])
        print(r.outline_text(os.path.relpath(os.path.realpath(a[1]), r.root), 20000))
    elif a and a[0] == "map":
        r = Repo(a[1] if len(a) > 1 else ".")
        print(r.map_text([], {}, 20000))
    elif a and a[0] == "langs":
        r = Repo(a[1] if len(a) > 1 else ".")
        print(dict(r.langs()), r.guess_tests())
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
