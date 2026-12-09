#!/usr/bin/env python3
"""Which steps of a Zotero chat run with no approval card. Standard library only.

related_sources.py --pre-tool calls decide() for each tool call, when `setup --auto-read` (and optionally
`--auto-add`) wrote an "approvals" block into reading_room.json. Anything this module does not recognise goes to the
user as a normal card. Three kinds of step pass:

- read: the Read, Grep and Glob tools, and Bash pipelines of read-only programs, on files inside the read roots
  (the chat folder, the wiki, the Zotero storage folder and any --read-root). Secrets folders never count.
- look up: read-only zotero-cli commands, WebSearch, and WebFetch to scholarly and standards sites.
- add (only with --auto-add): zotero-cli commands that only add to the library: papers, collections, an item into a
  collection, tags, notes and attachments. Before the first add of each day a copy of zotero.sqlite is saved, and
  every add is written to index/approvals.jsonl.

Editing a field, removing, deleting and merging always ask, and so does any write to a file.
"""
from __future__ import annotations

import ast
import hashlib
import itertools
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------------------------------------- paths

SECRET_PARTS = {".ssh", ".gnupg", ".aws", ".azure", ".claude", ".codex", ".config", ".git", ".docker", ".kube", ".npmrc", ".pypirc"}
SECRET_NAME = re.compile(r"(?i)^(\.env.*|.*\.(pem|key|p12|pfx|kdbx|keychain)|id_[a-z0-9]+|credentials.*|secrets?\..*|.*token.*|cookies\.sqlite|logins\.json|key[34]\.db)$")


def native(path: str) -> str:
    """Git Bash writes /d/Research for D:\\Research."""
    if sys.platform == "win32":
        m = re.match(r"^/([a-zA-Z])(/|$)(.*)$", path)
        if m:
            path = f"{m.group(1).upper()}:/{m.group(3)}"
    if path == "~" or path.startswith(("~/", "~\\")):
        path = str(Path.home()) + path[1:]
    return path


def full(path: str, cwd: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.join(native(cwd), native(path))))


def secret(resolved: str) -> bool:
    parts = re.split(r"[\\/]", resolved)
    return any(part.casefold() in SECRET_PARTS for part in parts) or bool(SECRET_NAME.match(parts[-1] if parts else ""))


def inside(path: str, roots: list[str], cwd: str) -> bool:
    if not path:
        return False
    if any(c in path for c in "*?["):  # a glob: its folder must be inside, and the pattern stays in that folder
        folder, name = os.path.split(native(path))
        if any(c in folder for c in "*?[") or SECRET_NAME.match(name.replace("*", "x")):
            return False
        resolved = full(folder or ".", cwd)
    else:
        resolved = full(path, cwd)
    if secret(resolved):
        return False
    return any(resolved == root or resolved.startswith(root.rstrip(os.sep) + os.sep) for root in roots)


# ---------------------------------------------------------------------------------------------------------- shell

@dataclass
class Word:
    text: str
    vars: set[str] = field(default_factory=set)  # $NAME used outside single quotes
    glob: bool = False  # an unquoted * ? or [
    quoted: bool = False


OPERATORS = ("&&", "||", ";;", ">>", "<<", "&>", ">&", "|", ";", "&", "<", ">", "(", ")")


def lex(command: str) -> list[Word | str] | None:
    """Words and operators, or None for anything this scanner does not follow (command substitution, odd expansions)."""
    out: list[Word | str] = []
    i, n = 0, len(command)
    word: Word | None = None

    def flush() -> None:
        nonlocal word
        if word is not None:
            out.append(word)
            word = None

    def start() -> Word:
        nonlocal word
        if word is None:
            word = Word("")
        return word

    def dollar(j: int, w: Word) -> int | None:
        """At command[j] == '$': a plain $NAME or ${NAME} is kept as text and noted; anything else is refused."""
        m = re.match(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))", command[j:])
        if not m:
            return None
        w.vars.add(m.group(1) or m.group(2))
        w.text += "${" + (m.group(1) or m.group(2)) + "}"
        return j + m.end()

    while i < n:
        c = command[i]
        if c == "'":
            end = command.find("'", i + 1)
            if end < 0:
                return None
            w = start()
            w.text += command[i + 1:end]
            w.quoted = True
            i = end + 1
        elif c == '"':
            w = start()
            w.quoted = True
            i += 1
            while True:
                if i >= n:
                    return None
                c = command[i]
                if c == '"':
                    i += 1
                    break
                if c == "\\" and i + 1 < n and command[i + 1] in '$`"\\\n':
                    w.text += command[i + 1]
                    i += 2
                elif c == "$":
                    j = dollar(i, w)
                    if j is None:
                        return None
                    i = j
                elif c == "`":
                    return None
                else:
                    w.text += c
                    i += 1
        elif c == "\\":
            if i + 1 < n and command[i + 1] == "\n":
                i += 2
                continue
            w = start()
            w.text += command[i + 1:i + 2]
            w.quoted = True
            i += 2
        elif c == "$":
            w = start()
            j = dollar(i, w)
            if j is None:
                return None
            i = j
        elif c == "`":
            return None
        elif c == "\n":
            flush()
            out.append(";")
            i += 1
        elif c in " \t\r":
            flush()
            i += 1
        else:
            op = None
            if c.isdigit() and word is None:  # 2>&1, 2>/dev/null: a file descriptor only at the start of a word
                m = re.match(r"\d(>&\d|>>?)", command[i:])
                op = m.group(0) if m else None
            elif c in "&|;<>()":
                m = re.match(r">&\d", command[i:])
                op = m.group(0) if m else next((o for o in OPERATORS if command.startswith(o, i)), None)
            if op is not None:
                flush()
                out.append(op)
                i += len(op)
            else:
                w = start()
                if c in "*?[":
                    w.glob = True
                w.text += c
                i += 1
    flush()
    return out


def commands(tokens: list[Word | str]) -> list[list[Word | str]] | None:
    """Split on | || && ; into simple commands. Redirects that only merge or drop output are removed; any other
    redirect, a background &, a subshell or a brace group is refused."""
    out: list[list[Word | str]] = [[]]
    depth, i = 0, 0
    while i < len(tokens):
        t = tokens[i]
        if isinstance(t, str):
            if t in ("|", "||", "&&", ";"):
                out.append([])
            elif t == "(" and not out[-1]:  # ( a; b ) only groups commands that are each checked
                depth += 1
                out.append([])
            elif t == ")" and depth:
                depth -= 1
                out.append([])
            elif re.fullmatch(r"\d?>&\d", t):  # 2>&1
                pass
            elif t in (">", "2>", "1>", "&>") and i + 1 < len(tokens) and isinstance(tokens[i + 1], Word) and tokens[i + 1].text == "/dev/null":
                i += 1
            else:
                return None
        else:
            if t.text in ("{", "}", "!", "[[", "]]") and not t.quoted:
                return None
            out[-1].append(t)
        i += 1
    if depth:
        return None
    return [c for c in out if c]


# ---------------------------------------------------------------------------------------------------------- programs

TEXT_TOOLS = {"which", "cat", "head", "tail", "cut", "wc", "sort", "uniq", "tr", "nl", "fold", "column", "tac", "rev", "paste",
              "ls", "tree", "stat", "file", "du", "basename", "dirname", "realpath", "readlink", "diff", "cmp",
              "md5sum", "sha256sum", "jq", "echo", "printf", "true", "pwd", "grep", "egrep", "fgrep", "rg", "find", "sed", "awk"}
PYTHONS = {"python", "python3", "py", "python3.12"}
FIND_ACTIONS = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
SAFE_MODULES = {"json", "sys", "re", "collections", "math", "statistics", "textwrap", "itertools", "functools", "string",
                "csv", "html", "unicodedata", "datetime", "operator"}
SAFE_BUILTINS = {"print", "len", "range", "enumerate", "zip", "sorted", "reversed", "min", "max", "sum", "abs", "round",
                 "int", "float", "str", "bool", "list", "dict", "set", "frozenset", "tuple", "isinstance", "any", "all",
                 "map", "filter", "repr", "format", "next", "iter", "chr", "ord", "divmod", "hash", "slice", "None",
                 "True", "False", "Exception", "ValueError", "KeyError", "TypeError", "IndexError", "StopIteration",
                 "AttributeError", "SystemExit", "UnicodeDecodeError", "isinstance", "callable"}
SYS_ATTRS = {"stdin", "stdout", "stderr", "argv", "exit", "maxsize"}


def safe_python(code: str) -> bool:
    """A short script that reads standard input and prints. No open(), no imports beyond text handling, no dunders."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    defined: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name.split(".")[0] for a in node.names] if isinstance(node, ast.Import) else [(node.module or "").split(".")[0]]
            if any(name not in SAFE_MODULES for name in names) or (isinstance(node, ast.ImportFrom) and node.level):
                return False
            defined.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            defined.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.Lambda, ast.ClassDef)):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                defined.add(node.name)
            args = node.args if not isinstance(node, ast.ClassDef) else None
            if args is not None:
                for a in [*args.posonlyargs, *args.args, *args.kwonlyargs, *(x for x in (args.vararg, args.kwarg) if x)]:
                    defined.add(a.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            defined.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal, ast.AsyncFunctionDef, ast.Await)):
            return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                return False
            if isinstance(node.value, ast.Name) and node.value.id == "sys" and node.attr not in SYS_ATTRS:
                return False
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in defined and node.id not in SAFE_BUILTINS and node.id not in SAFE_MODULES:
                return False
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "__" in node.value:
            return False
    return True


SED_COMMANDS = set("pPdDqQ=nNgGhHxlbtTzyaic:{}")


def safe_sed_script(script: str) -> bool:
    """Addresses and commands that only print. w, W, r, R, e and s///w or s///e are refused."""
    i, n = 0, len(script)

    def regex(j: int, delim: str) -> int | None:
        j += 1
        while j < n:
            if script[j] == "\\":
                j += 2
                continue
            if script[j] == delim:
                return j + 1
            j += 1
        return None

    def address(j: int) -> int | None:
        if j < n and script[j].isdigit():
            while j < n and (script[j].isdigit() or script[j] == "~"):
                j += 1
            return j
        if j < n and script[j] == "$":
            return j + 1
        if j < n and script[j] == "/":
            return regex(j, "/")
        if j < n and script[j] == "\\" and j + 1 < n:
            return regex(j + 1, script[j + 1])
        return j

    while i < n:
        while i < n and script[i] in " \t\n;":
            i += 1
        if i >= n:
            break
        j = address(i)
        if j is None:
            return False
        if j < n and script[j] == ",":
            j = address(j + 1)
            if j is None:
                return False
        while j < n and script[j] in " !":
            j += 1
        if j >= n:
            return False
        cmd = script[j]
        if cmd == "s":
            if j + 1 >= n:
                return False
            delim = script[j + 1]
            k = regex(j + 1, delim)
            k = regex(k - 1, delim) if k is not None else None
            if k is None:
                return False
            flags = ""
            while k < n and script[k] not in ";\n}":
                flags += script[k]
                k += 1
            if not re.fullmatch(r"[gpIiMm0-9 ]*", flags):
                return False
            i = k
        elif cmd == "y":
            k = regex(j + 1, script[j + 1]) if j + 1 < n else None
            k = regex(k - 1, script[j + 1]) if k is not None else None
            if k is None:
                return False
            i = k
        elif cmd in "aic":
            end = script.find("\n", j)
            i = n if end < 0 else end
        elif cmd in ":bTt":
            end = min([x for x in (script.find(";", j), script.find("\n", j)) if x >= 0] or [n])
            i = end
        elif cmd in SED_COMMANDS:
            i = j + 1
        else:
            return False
    return True


def safe_awk_program(program: str) -> bool:
    return not re.search(r"system|getline|\||(print|printf)\b[^;{}]*>|close\s*\(|fflush|ENVIRON|PROCINFO", program)


@dataclass
class Shell:
    cwd: str
    roots: list[str]
    values: dict[str, list[str]] = field(default_factory=dict)  # loop and assignment values

    def expand(self, word: Word) -> list[str] | None:
        if not word.vars:
            return [word.text]
        if any(v not in self.values for v in word.vars):
            return None
        names = sorted(word.vars)
        choices = list(itertools.product(*(self.values[v] for v in names)))
        if len(choices) > 60:
            return None
        out = []
        for combo in choices:
            text = word.text
            for name, value in zip(names, combo):
                text = text.replace("${" + name + "}", value)
            out.append(text)
        return out

    def path_ok(self, text: str) -> bool:
        return inside(text, self.roots, self.cwd)


def looks_like_path(text: str, cwd: str) -> bool:
    if text in ("-", "") or text.startswith("-"):
        return False
    if "/" in text or "\\" in text or text.startswith("~"):
        return True
    if re.search(r"\.[A-Za-z0-9]{1,5}$", text):
        return True
    return os.path.exists(os.path.join(native(cwd), text))


def read_tool_ok(name: str, args: list[str], shell: Shell) -> bool:
    """A read-only program with its arguments already expanded."""
    if name in ("echo", "printf", "true", "pwd", "tr", "which"):  # these never open a file; tr reads only its input
        return True
    if name == "find":
        if any(a in FIND_ACTIONS for a in args):
            return False
        starts = []
        for a in args:
            if a.startswith(("-", "(", "!", ")")):
                break
            starts.append(a)
        return all(shell.path_ok(p) for p in (starts or ["."]))
    files: list[str] = []
    rest = list(args)
    if name in ("grep", "egrep", "fgrep", "rg"):
        pattern_given = any(a in ("-e", "-f", "--regexp", "--file") or a.startswith(("--regexp=", "--file=")) for a in rest)
        positional, skip = [], False
        for k, a in enumerate(rest):
            if skip:
                skip = False
                if rest[k - 1] in ("-f", "--file"):
                    files.append(a)
                continue
            if a in ("-e", "-f", "--regexp", "--file", "-m", "-A", "-B", "-C", "--max-count", "--include", "--exclude", "-g", "--glob"):
                skip = True
                continue
            if a.startswith("-") and a != "-":
                continue
            positional.append(a)
        files += positional if pattern_given else positional[1:]
        if any(a in ("-r", "-R", "--recursive") or re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*", a) for a in rest) and not files:
            files = ["."]
        return all(shell.path_ok(f) for f in files)
    if name == "sed":
        if any(a in ("-i", "--in-place") or a.startswith(("-i", "--in-place")) or a in ("-f", "--file") for a in rest):
            return False
        scripts, positional, skip = [], [], False
        for k, a in enumerate(rest):
            if skip:
                scripts.append(a)
                skip = False
                continue
            if a in ("-e", "--expression"):
                skip = True
                continue
            if a.startswith("-") and a != "-":
                continue
            positional.append(a)
        if not scripts:
            if not positional:
                return False
            scripts, positional = [positional[0]], positional[1:]
        return all(safe_sed_script(s) for s in scripts) and all(shell.path_ok(f) for f in positional if f != "-")
    if name == "awk":
        if any(a in ("-f", "--file", "-i", "--include", "-l", "--load") for a in rest):
            return False
        positional, skip = [], False
        for a in rest:
            if skip:
                skip = False
                continue
            if a in ("-F", "-v", "--field-separator", "--assign"):
                skip = True
                continue
            if a.startswith("-") and a != "-":
                continue
            positional.append(a)
        if not positional or not safe_awk_program(positional[0]):
            return False
        return all(shell.path_ok(f) for f in positional[1:] if f != "-" and "=" not in f)
    if name == "sort" and any(a in ("-o", "--output") or a.startswith(("-o", "--output")) for a in rest):
        return False
    if name == "uniq":
        positional = [a for a in rest if not a.startswith("-")]
        if len(positional) > 1:  # uniq IN OUT writes OUT
            return False
    if name == "jq" and any(a in ("-f", "--from-file", "--rawfile", "--slurpfile") for a in rest):
        return False
    if name in ("cut", "head", "tail", "fold", "nl", "column", "paste", "tr", "wc", "sort", "uniq", "cat", "tac", "rev"):
        values_after = {"-c", "-n", "-f", "-d", "-b", "-k", "-t", "-w", "-s", "--bytes", "--lines", "--fields", "--delimiter"}
        skip = False
        for a in rest:
            if skip:
                skip = False
                continue
            if a in values_after:
                skip = True
                continue
            if not a.startswith("-") and looks_like_path(a, shell.cwd):
                files.append(a)
        return all(shell.path_ok(f) for f in files)
    if name in ("ls", "tree", "stat", "file", "du", "basename", "dirname", "realpath", "readlink", "diff", "cmp", "md5sum", "sha256sum", "jq"):
        positional = [a for a in rest if not a.startswith("-")]
        if name in ("basename", "dirname"):
            return True
        if name == "jq":
            positional = positional[1:]
        if name in ("ls", "tree", "du") and not positional:
            positional = ["."]
        return all(shell.path_ok(p) for p in positional)
    return False


# ---------------------------------------------------------------------------------------------------------- zotero-cli

ZOTERO_READ = {
    "search": None, "s": None, "read": None, "outline": None, "related": None, "coverage": None, "path": None,
    "layout": None, "synthesize": None, "export": None, "open": None,
    "get": {"metadata", "fulltext", "bibtex", "collections", "collection-items", "children", "tags", "recent", "libraries", "feeds", "feed-items"},
    "g": {"metadata", "fulltext", "bibtex", "collections", "collection-items", "children", "tags", "recent", "libraries", "feeds", "feed-items"},
    "annotations": {"list", "preview"}, "ann": {"list", "preview"},
    "notes": {"list"}, "n": {"list"},
    "collections": {"search"}, "coll": {"search"},
    "duplicates": {"find"}, "library": {"list"}, "db": {"status", "inspect", "batch-status"},
}
FETCHING_FLAGS = {"--positions", "--pdf-extraction"}  # these make a read download files, so they ask
ZOTERO_FLAG_VALUES = {"--limit", "--mode", "--find", "--start-page", "--end-page", "--item-key", "--direction", "--collection",
                      "--style", "--format", "--pages", "--page", "--annotation", "--tag", "--method", "-c", "--collections",
                      "--tags", "--if-exists", "--attach-mode", "--attach-file", "--title", "--text", "--parent", "--item-keys",
                      "--add-to", "--filepath", "--item-type", "--file", "--url", "--filename", "--bibtex", "--add-tags", "--library-id",
                      "--library-type", "--detail", "--fields", "--query", "--qmode", "--sort", "--direction", "--offset"}


def zotero_cli(args: list[str], shell: Shell) -> str | None:
    """'read', 'add' or None (ask)."""
    if any(a in ("-h", "--help", "--json-schema") for a in args):
        return "read"
    if any(a.split("=")[0] in FETCHING_FLAGS for a in args):
        return None
    positional, flags, k = [], {}, 0
    while k < len(args):
        a = args[k]
        if a.startswith("-"):
            name, _, value = a.partition("=")
            if not value and name in ZOTERO_FLAG_VALUES and k + 1 < len(args):
                value = args[k + 1]
                k += 1
            flags.setdefault(name, []).append(value)
        else:
            positional.append(a)
        k += 1
    if not positional:
        return None
    command, sub = positional[0], (positional[1] if len(positional) > 1 else "")
    if command in ZOTERO_READ:
        subs = ZOTERO_READ[command]
        if subs is None or sub in subs:
            return "read"
    paths_ok = all(shell.path_ok(p) for name in ("--attach-file", "--filepath", "--file") for p in flags.get(name, []))
    if command == "add" and sub in ("doi", "url", "isbn", "pmid", "bibtex", "csl-json", "file", "folder"):
        if sub == "folder" and len(positional) > 2 and not shell.path_ok(positional[2]):
            return None
        if any(v == "duplicate" for v in flags.get("--if-exists", [])):
            return None
        return "add" if paths_ok else None
    if command in ("collections", "coll") and sub == "create":
        return "add"
    if command in ("collections", "coll") and sub == "manage" and "--remove-from" not in flags and "--add-to" in flags:
        return "add"
    if command in ("notes", "n") and sub == "create":
        return "add"
    if command == "edit" and set(flags) <= {"--add-tags", "--json"} and "--add-tags" in flags:
        return "add"
    if command == "attach" and set(flags) <= {"--file", "--url", "--filename", "--link", "--json"}:
        return "add" if paths_ok else None
    return None


# ---------------------------------------------------------------------------------------------------------- one Bash call

def classify_bash(command: str, cwd: str, roots: list[str], allow_add: bool) -> str | None:
    tokens = lex(command)
    if tokens is None:
        return None
    parts = commands(tokens)
    if not parts:
        return None
    shell = Shell(cwd=cwd, roots=roots)
    kinds: set[str] = set()
    loops: list[str] = []
    for part in parts:
        words = [w for w in part if isinstance(w, Word)]
        first = words[0].text if not words[0].quoted else ""
        if first == "for" and len(words) >= 3 and words[2].text == "in" and re.fullmatch(r"[A-Za-z_]\w*", words[1].text):
            values: list[str] = []
            for w in words[3:]:
                expanded = shell.expand(w)
                if expanded is None:
                    return None
                values += expanded
            shell.values[words[1].text] = values
            loops.append(words[1].text)
            continue
        if first == "done" and len(words) == 1:
            if not loops:
                return None
            loops.pop()
            continue
        if first == "do":
            words = words[1:]
            if not words:
                continue
        m = re.fullmatch(r"([A-Za-z_]\w*)=(.*)", words[0].text, re.S)
        if m and len(words) == 1:  # f=paper.txt, used later as $f
            expanded = shell.expand(Word(m.group(2), words[0].vars))
            if expanded is None:
                return None
            shell.values[m.group(1)] = expanded
            continue
        if m:
            return None  # an environment change for one command
        expanded_words: list[list[str]] = []
        for w in words:
            e = shell.expand(w)
            if e is None:
                return None
            expanded_words.append(e)
        combos = list(itertools.product(*expanded_words))
        if len(combos) > 60:
            return None
        for combo in combos:
            kind = classify_simple(list(combo), shell, allow_add)
            if kind is None:
                return None
            kinds.add(kind)
    if loops:
        return None
    return "add" if "add" in kinds else ("read" if kinds else None)


def classify_simple(words: list[str], shell: Shell, allow_add: bool) -> str | None:
    if not words:
        return "read"
    name = os.path.basename(native(words[0])).removesuffix(".exe").removesuffix(".EXE")
    args = words[1:]
    if name == "timeout" and args and re.fullmatch(r"\d+[smh]?", args[0]):
        return classify_simple(args[1:], shell, allow_add)
    if name == "cd":
        if len(args) != 1:
            return None
        shell.cwd = full(args[0], shell.cwd)
        return "read"
    if name == "zotero-cli":
        kind = zotero_cli(args, shell)
        return kind if kind == "read" or (kind == "add" and allow_add) else None
    if name in PYTHONS:
        rest = [a for a in args if a not in ("-I", "-X", "utf8", "-u", "-B", "-E", "-s", "-S")]
        if len(rest) >= 2 and rest[0] == "-c" and safe_python(rest[1]):
            return "read"
        return None
    if name in TEXT_TOOLS:
        return "read" if read_tool_ok(name, args, shell) else None
    return None


# ---------------------------------------------------------------------------------------------------------- the web

# A site and every name under it: doi.org covers dx.doi.org, sae.org covers saemobilus.sae.org.
SCHOLARLY_SITES = {
    "openalex.org", "crossref.org", "doi.org", "arxiv.org", "semanticscholar.org", "nih.gov", "unpaywall.org", "core.ac.uk",
    "scholar.archive.org", "osti.gov", "nasa.gov", "dtic.mil", "sciencedirect.com", "elsevier.com", "springer.com", "wiley.com",
    "tandfonline.com", "asme.org", "sae.org", "astm.org", "iso.org", "icao.int", "easa.europa.eu", "mdpi.com", "acs.org", "aip.org",
    "iop.org", "nature.com", "science.org", "aps.org", "cambridge.org", "oup.com", "ieee.org", "acm.org", "aiaa.org", "researchgate.net",
    "zenodo.org", "figshare.com", "biorxiv.org", "medrxiv.org", "chemrxiv.org", "copernicus.org", "wikipedia.org", "gpps.global",
    "optica.org", "osapublishing.org", "frontiersin.org", "cell.com", "pnas.org", "annualreviews.org", "jst.go.jp", "hal.science",
    "sagepub.com", "emerald.com", "degruyter.com", "rsc.org", "worldscientific.com", "plos.org", "pubpub.org", "scielo.org",
}


def web_ok(tool: str, given: dict[str, Any], extra_sites: list[str]) -> bool:
    """A web search, or a page on a scholarly or standards site. Any other site asks."""
    if tool == "WebSearch":
        return True
    parts = urllib.parse.urlsplit(str(given.get("url") or ""))
    host = (parts.hostname or "").casefold()
    sites = SCHOLARLY_SITES | {s.casefold() for s in extra_sites}
    return (parts.scheme in ("https", "http") and not parts.username and not parts.password
            and any(host == s or host.endswith("." + s) for s in sites))


# ---------------------------------------------------------------------------------------------------------- backups

KEEP_BACKUPS = 14


def daily_backup(root: Path, data: str, today: str | None = None) -> Path:
    """A consistent copy of zotero.sqlite, once a day, before the first add. Zotero keeps the file open, so the main file
    and its write-ahead log are copied together until two reads agree, then folded into one file and checked."""
    today = today or time.strftime("%Y-%m-%d")
    folder = root / "backups"
    target = folder / f"zotero-{today}.sqlite"
    if target.exists():
        return target
    source = Path(data)
    names = [n for n in ("zotero.sqlite", "zotero.sqlite-wal") if (source / n).exists()]
    if "zotero.sqlite" not in names:
        raise FileNotFoundError(source / "zotero.sqlite")
    folder.mkdir(parents=True, exist_ok=True)
    work = folder / f".copy-{os.getpid()}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    try:
        def digest(base: Path) -> list[str]:
            return [hashlib.sha256((base / n).read_bytes()).hexdigest() for n in names]
        for _ in range(5):
            before = digest(source)
            for n in names:
                shutil.copy2(source / n, work / n)
            if digest(source) == before == digest(work):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("the database kept changing while it was copied")
        con = sqlite3.connect(work / "zotero.sqlite")
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            con.execute("PRAGMA journal_mode=DELETE")
            if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("the copy failed its check")
        finally:
            con.close()
        os.replace(work / "zotero.sqlite", target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    for old in sorted(folder.glob("zotero-*.sqlite"))[:-KEEP_BACKUPS]:
        try:
            old.unlink()
        except OSError:  # open somewhere else; it goes next time
            pass
    return target


# ---------------------------------------------------------------------------------------------------------- decide

def roots_for(event: dict[str, Any], settings: dict[str, Any]) -> list[str]:
    cwd = str(event.get("cwd") or os.getcwd())
    found = [cwd]
    vault = str(settings.get("vault") or "")
    if vault:
        found.append(str(Path(vault) / "wiki"))
    data = str(settings.get("zotero_data") or "")
    if data:
        found.append(str(Path(data) / "storage"))
    found += [str(p) for p in (settings.get("approvals") or {}).get("read_roots", [])]
    return [os.path.normcase(os.path.realpath(native(p))) for p in found]


def decide(event: dict[str, Any], settings: dict[str, Any]) -> str | None:
    """'read' or 'add' when the step may run with no card, else None."""
    rules = settings.get("approvals") or {}
    if not rules.get("read"):
        return None
    tool, given = str(event.get("tool_name") or ""), event.get("tool_input") or {}
    cwd = str(event.get("cwd") or os.getcwd())
    roots = roots_for(event, settings)
    if tool == "Bash":
        return classify_bash(str(given.get("command") or ""), cwd, roots, bool(rules.get("add")))
    if tool in ("Read", "Grep", "Glob"):
        path = str(given.get("file_path") or given.get("path") or ("." if tool != "Read" else ""))
        return "read" if inside(path, roots, cwd) else None
    if tool in ("WebSearch", "WebFetch"):
        return "read" if web_ok(tool, given, list(rules.get("web_sites") or [])) else None
    return None


def log(root: Path, event: dict[str, Any], kind: str, note: str = "") -> None:
    row = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": event.get("session_id") or "", "kind": kind,
           "tool": event.get("tool_name"), "input": json.dumps(event.get("tool_input") or {}, ensure_ascii=False)[:600], "note": note}
    (root / "index").mkdir(parents=True, exist_ok=True)
    with (root / "index" / "approvals.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def run(root: Path, event: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any] | None:
    """The hook's answer for one tool call, or None to leave it to the card."""
    kind = decide(event, settings)
    if kind is None:
        return None
    reason = "Reading Room: reading or looking up only" if kind == "read" else "Reading Room: adds to Zotero only"
    if kind == "add":
        try:
            backup = daily_backup(root, str(settings.get("zotero_data") or ""))
        except Exception as error:  # no backup, no add without a card
            print(f"approvals: backup failed, so this step asks: {error}", file=sys.stderr)
            return None
        log(root, event, kind, f"backup {backup.name}")
        reason += f" (today's backup: {backup.name})"
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "permissionDecisionReason": reason}}
