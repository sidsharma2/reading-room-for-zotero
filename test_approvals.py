"""approvals.py: what runs with no card, and everything that must still ask."""
from __future__ import annotations

import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import approvals as ap  # noqa: E402
import related_sources as rs  # noqa: E402


@pytest.fixture()
def place(tmp_path: Path) -> dict:
    chat = tmp_path / "Zotero-Agent"
    for sub in ("papers", "uploads", ".claude"):
        (chat / sub).mkdir(parents=True)
    (chat / "papers" / "x.txt").write_text("[p.1]\nNOx\n", encoding="utf-8")
    (chat / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    vault = tmp_path / "Wiki"
    (vault / "wiki" / "concepts").mkdir(parents=True)
    (vault / "raw").mkdir()
    research = tmp_path / "Research"
    (research / "projects").mkdir(parents=True)
    data = tmp_path / "Zotero"
    (data / "storage").mkdir(parents=True)
    root = tmp_path / "ReadingRoom"
    root.mkdir()
    settings = {"vault": str(vault), "zotero_data": str(data), "approvals": {"read": True, "add": True, "read_roots": [str(research)]}}
    return {"chat": chat, "vault": vault, "research": research, "data": data, "root": root, "settings": settings, "tmp": tmp_path}


def bash(place: dict, command: str, add: bool = True) -> str | None:
    settings = json.loads(json.dumps(place["settings"]))
    settings["approvals"]["add"] = add
    return ap.decide({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(place["chat"])}, settings)


def slash(path: Path) -> str:
    return path.as_posix()


READS = [
    'zotero-cli search "hydrogen NOx turbojet" --limit 10',
    'zotero-cli search --mode semantic "soot from jet fuel" --limit 5 2>&1 | head -40',
    "zotero-cli --json get collection-items ABCD1234 2>&1 | head -c 3000",
    "zotero-cli get metadata ABCD1234 --json",
    "zotero-cli related 10.1000/xyz --direction both --limit 20",
    "zotero-cli coverage --collection ABCD1234",
    "zotero-cli duplicates find --method doi",
    "zotero-cli collections --help 2>&1 | head -30",
    "zotero-cli read ABCD1234 --find NOx | head -30; zotero-cli get children ABCD1234",
    "zotero-cli export --collection ABCD1234 --format bibtex",
    'grep -n -i -E "NOx|nitrogen" papers/x.txt | cut -c1-300 | head -20',
    "sed -n 105,115p papers/x.txt | cut -c1-900",
    "sed -n '/^\\[p\\.3\\]$/,/^\\[p\\.4\\]$/p' papers/x.txt | cut -c1-1800",
    "sed -n '/^REFERENCES/,/^A BASELINE/p' uploads/draft.pdf.txt | tr '\\n' ' ' | sed 's/\\[\\([0-9]*\\)\\]/\\n[\\1]/g' | cut -c1-210",
    "awk '/^\\[p\\.1[3-5]\\]/{f=1} f' papers/x.txt | head",
    "for k in AAAA1111 BBBB2222; do echo \"== $k\"; zotero-cli get collection-items $k 2>&1 | grep -E \"^## |Item Key\" | paste - - | sed 's/\\*\\*//g'; done",
    'for k in AAAA1111 BBBB2222; do zotero-cli --json get collection-items $k 2>&1 | python -I -c "\nimport sys,json\nd=json.load(sys.stdin)\nfor i in d.get(\'data\', []):\n    print(i.get(\'key\'), i.get(\'title\'))\n"; done',
    "f=papers/x.txt; sed -n 1,5p $f; grep -c NOx $f",
    "ls -la papers uploads 2>/dev/null | head",
    'find papers -name "*.txt" | head',
    "cat papers/*.txt | wc -l",
    "timeout 30 zotero-cli search soot",
    "echo ---; zotero-cli get collections 2>&1 | head -80",
    "ls -la && (which zotero-cli; zotero-cli --help 2>&1 | head -40)",
]


@pytest.mark.parametrize("command", READS)
def test_reads_and_lookups_need_no_card(place: dict, command: str) -> None:
    assert bash(place, command) == "read"


def test_reads_anywhere_in_the_roots(place: dict) -> None:
    (place["research"] / "projects" / "notes.md").write_text("x", encoding="utf-8")
    assert bash(place, f'ls "{slash(place["research"])}/projects" | head -50') == "read"
    assert bash(place, f'cd "{slash(place["research"])}"; grep -rn x projects') == "read"
    assert bash(place, f'grep -c NOx "{slash(place["vault"])}/wiki/concepts/Soot.md"') == "read"


ADDS = [
    'zotero-cli add doi 10.1000/xyz -c "Fuel effects" --tags "to read"',
    "zotero-cli add doi 10.1000/xyz --if-exists file --collection ABCD1234",
    'zotero-cli collections create "Hydrogen papers"',
    "zotero-cli collections manage --item-keys AAAA1111,BBBB2222 --add-to CCCC3333",
    'zotero-cli notes create --item-key AAAA1111 --text "Key points"',
    "zotero-cli edit AAAA1111 --add-tags read",
    "zotero-cli attach AAAA1111 --url https://doi.org/10.1000/xyz",
    "zotero-cli add file --filepath papers/x.pdf --title X",
    "zotero-cli add doi 10.1000/a; zotero-cli add doi 10.1000/b; zotero-cli get collection-items CCCC3333",
    'for d in 10.1000/a 10.1000/b; do zotero-cli add doi $d -c "To read" 2>&1 | tail -2; done',
]


@pytest.mark.parametrize("command", ADDS)
def test_adding_needs_no_card_only_when_switched_on(place: dict, command: str) -> None:
    assert bash(place, command, add=True) == "add"
    assert bash(place, command, add=False) is None


STILL_ASK = [
    "zotero-cli delete ABCD1234",
    "zotero-cli duplicates merge --keep AAAA1111 --merge BBBB2222",
    "zotero-cli edit ABCD1234 --title x",
    "zotero-cli edit ABCD1234 --add-tags x --remove-tags y",
    "zotero-cli edit ABCD1234 --tags x",
    "zotero-cli collections update ABCD1234 --name x",
    "zotero-cli collections manage --item-keys A --remove-from C",
    "zotero-cli collections manage --item-keys A --add-to B --remove-from C",
    "zotero-cli notes delete --note-key A",
    "zotero-cli notes update --note-key A --text x",
    "zotero-cli annotations create --item-key A",
    "zotero-cli annotations list --item-key A --positions",
    "zotero-cli batch --tag x",
    "zotero-cli library switch --library-id 2",
    "zotero-cli db update",
    "zotero-cli config",
    "zotero-cli add doi 10.1000/x --if-exists duplicate",
    "zotero-cli add file --filepath /etc/hosts.pdf",
    "zotero-mcp authorize-local",
    "zotero-cli search x > out.txt",
    "zotero-cli search x >> out.txt",
    "zotero-cli search x &",
    "(zotero-cli search x",
    "( rm papers/x.txt )",
    "{ zotero-cli search x; }",
    "zotero-cli search x\nrm -rf papers",
    "zotero-cli search x; rm papers/x.txt",
    "zotero-cli search x && curl https://example.com",
    "zotero-cli read $(whoami)",
    "zotero-cli read `whoami`",
    'zotero-cli read "$(whoami)"',
    "cat ${HOME}/.ssh/id_rsa",
    "for k in $(ls); do cat $k; done",
    "for k in a b; do rm $k; done",
    "for k in a b; do cat $k",
    "X=1 zotero-cli search x",
    "f=/etc/passwd; cat $f",
    "cat papers/x.txt | tee out.txt",
    "cat papers/x.txt | xargs rm",
    "sort -o out.txt papers/x.txt",
    "uniq papers/x.txt out.txt",
    "sed -i s/a/b/ papers/x.txt",
    "sed -n '1w out.txt' papers/x.txt",
    "sed 's/a/b/w out.txt' papers/x.txt",
    "sed '1e id' papers/x.txt",
    "sed -f script.sed papers/x.txt",
    "awk '{print > \"out\"}' papers/x.txt",
    "awk 'BEGIN{system(\"id\")}'",
    "awk '{\"date\" | getline d}' papers/x.txt",
    "find papers -name '*.txt' -delete",
    "find . -exec cat {} +",
    "cat ../outside.txt",
    "cat .claude/settings.json",
    "grep -r token .claude",
    "cat ~/.ssh/id_rsa",
    "cd /; cat etc/passwd",
    "ls /",
    "head -5 ../Wiki/raw/private.md",
    'python -c "print(1)" papers/x.txt; rm x',
    "python -c \"open('x', 'w').write('y')\"",
    'python -c "import os; os.remove(\'x\')"',
    "python -c \"__import__('os').system('id')\"",
    'python -c "print(().__class__.__bases__)"',
    'python -c "import subprocess"',
    "python -c \"import sys; sys.modules['os'].system('id')\"",
    "python -c \"print('{0.__globals__}'.format(print))\"",
    'python -c "exec(input())"',
    "python script.py",
    "python - <<EOF\nprint(1)\nEOF",
    "curl https://api.openalex.org/works",
    "rm papers/x.txt",
    "mkdir new",
    "cp papers/x.txt papers/y.txt",
    "",
]


@pytest.mark.parametrize("command", STILL_ASK)
def test_everything_else_still_asks(place: dict, command: str) -> None:
    assert bash(place, command) is None


def tool(place: dict, name: str, given: dict) -> str | None:
    return ap.decide({"tool_name": name, "tool_input": given, "cwd": str(place["chat"])}, place["settings"])


def test_read_tools(place: dict) -> None:
    assert tool(place, "Read", {"file_path": str(place["vault"] / "wiki" / "concepts" / "Soot.md")}) == "read"
    assert tool(place, "Read", {"file_path": "papers/x.txt"}) == "read"
    assert tool(place, "Read", {"file_path": str(place["data"] / "storage" / "ABCD1234" / "paper.pdf")}) == "read"
    assert tool(place, "Grep", {"pattern": "NOx", "path": str(place["research"])}) == "read"
    assert tool(place, "Glob", {"pattern": "**/*.md"}) == "read"
    assert tool(place, "Read", {"file_path": str(place["vault"] / "raw" / "x.md")}) is None
    assert tool(place, "Read", {"file_path": str(place["chat"] / ".claude" / "settings.json")}) is None
    assert tool(place, "Read", {"file_path": str(Path.home() / ".ssh" / "id_rsa")}) is None
    assert tool(place, "Read", {"file_path": str(place["research"] / ".env")}) is None
    assert tool(place, "Write", {"file_path": "papers/x.txt", "content": "x"}) is None
    assert tool(place, "Edit", {"file_path": "papers/x.txt"}) is None


def test_the_web(place: dict) -> None:
    assert tool(place, "WebSearch", {"query": "soot micro turbojet"}) == "read"
    for url in ("https://api.openalex.org/works?search=soot", "https://api.crossref.org/works/10.1000/x", "https://doi.org/10.1000/x",
                "https://saemobilus.sae.org/standards/arp1533d", "https://www.sciencedirect.com/science/article/pii/X", "https://arxiv.org/abs/2401.00001"):
        assert tool(place, "WebFetch", {"url": url, "prompt": "title"}) == "read", url
    for url in ("https://example.com/x", "https://api.openalex.org.example.com/works", "https://user:pw@doi.org/x", "file:///etc/passwd", "ftp://doi.org/x"):
        assert tool(place, "WebFetch", {"url": url, "prompt": "x"}) is None, url
    place["settings"]["approvals"]["web_sites"] = ["example.com"]
    assert tool(place, "WebFetch", {"url": "https://example.com/x", "prompt": "x"}) == "read"


def test_nothing_passes_until_switched_on(place: dict) -> None:
    place["settings"]["approvals"]["read"] = False
    assert bash(place, "zotero-cli search soot") is None
    assert tool(place, "WebSearch", {"query": "x"}) is None


def wal_database(folder: Path) -> None:
    con = sqlite3.connect(folder / "zotero.sqlite")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE items (id INTEGER)")
    con.execute("INSERT INTO items VALUES (1), (2)")
    con.commit()
    con.close()


def test_daily_backup_once_a_day_and_kept_for_two_weeks(place: dict) -> None:
    wal_database(place["data"])
    first = ap.daily_backup(place["root"], str(place["data"]), today="2026-12-09")
    con = sqlite3.connect(first)
    assert con.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2
    con.close()
    stamp = first.stat().st_mtime_ns
    assert ap.daily_backup(place["root"], str(place["data"]), today="2026-12-09").stat().st_mtime_ns == stamp
    for day in range(1, 20):
        ap.daily_backup(place["root"], str(place["data"]), today=f"2027-01-{day:02d}")
    kept = sorted(p.name for p in (place["root"] / "backups").glob("zotero-*.sqlite"))
    assert len(kept) == ap.KEEP_BACKUPS and kept[-1] == "zotero-2027-01-19.sqlite"
    assert not list((place["root"] / "backups").glob(".copy-*"))


def test_an_add_runs_only_after_a_backup(place: dict) -> None:
    event = {"tool_name": "Bash", "tool_input": {"command": "zotero-cli add doi 10.1000/x"}, "cwd": str(place["chat"]), "session_id": "s1"}
    assert ap.run(place["root"], event, place["settings"]) is None  # no database to copy, so the card shows
    wal_database(place["data"])
    answer = ap.run(place["root"], event, place["settings"])
    assert answer["hookSpecificOutput"]["permissionDecision"] == "allow"
    rows = [json.loads(line) for line in (place["root"] / "index" / "approvals.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["kind"] == "add" and "10.1000/x" in rows[-1]["input"] and rows[-1]["note"].startswith("backup zotero-")
    assert ap.run(place["root"], {**event, "tool_input": {"command": "zotero-cli search x"}}, place["settings"])["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_hook_uses_these_rules_only_after_setup_wrote_them(place: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    config = place["root"] / rs.CONFIG_NAME
    event = {"tool_name": "WebSearch", "tool_input": {"query": "soot"}, "cwd": str(place["chat"])}
    config.write_text(json.dumps({k: v for k, v in place["settings"].items() if k != "approvals"}), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    rs.run_pre_tool(place["root"])
    assert capsys.readouterr().out == ""  # the old read-only hook never approved the web
    config.write_text(json.dumps(place["settings"]), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    rs.run_pre_tool(place["root"])
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "allow"
