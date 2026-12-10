"""Papers saved twice, and merging each copy into the older item.

Saving a paper from the browser makes a new Zotero item even when the library already holds it, so a collection can
end up with two of the same paper and a .bib export with two entries. This finds items added in the last few days
that are a copy of another item and merges each copy into the older one with `zotero-cli duplicates merge`. The older
item keeps its citation key, so drafts that cite it keep working, and it takes the copy's PDF, collections and tags.
The copy goes to Zotero's trash, where it can be restored.

Two items are one paper when they share a DOI. Without a DOI on both, they must have the same long title, the same
first author and years at most one apart (online and print dates differ), and the same item type, except that a saved
web page of an article counts as a copy of it. A standard or report needs the same number as well, because every
edition has the same title, and a conference paper is never merged into its journal version unless the DOIs match.

Reading uses a copy of zotero.sqlite, so Zotero can stay open; merging needs Zotero running, and takes the same daily
backup as the approvals hook first.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

MIN_TITLE = 25
SKIP_TYPES = ("attachment", "note", "annotation")
NUMBER_FIELDS = ("number", "reportNumber", "patentNumber", "billNumber", "docketNumber")
EDITIONS = {"standard", "report"}  # every edition has the same title, so only a matching number makes a copy
FIELDS = ("title", "DOI", "date", "extra", "citationKey", *NUMBER_FIELDS)


@dataclass
class Item:
    key: str
    added: str
    kind: str
    title: str = ""
    doi: str = ""
    year: int | None = None
    author: str = ""
    number: str = ""
    cite_key: str = ""
    pdfs: int = 0
    collections: list[str] = field(default_factory=list)

    @property
    def plain_title(self) -> str:
        return plain_title(self.title, self.kind)


@dataclass
class Group:
    keeper: Item
    copies: list[Item]
    reason: str


def plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    text = re.sub(r"<[^>]+>|&\w+;", " ", text)
    return re.sub(r"[^a-z0-9]+", "", text)


def plain_title(title: str, kind: str) -> str:
    """A saved web page is titled like "Title | Journal | Publisher"; only the part before the first bar is the paper."""
    if kind == "webpage":
        title = title.split(" | ", 1)[0]
    return plain(title)


def plain_doi(text: str) -> str:
    text = text.strip().casefold()
    return re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", text)


def year_of(date: str) -> int | None:
    match = re.match(r"(\d{4})", date or "")
    return int(match.group(1)) if match and match.group(1) != "0000" else None


def snapshot(data: Path) -> tuple[sqlite3.Connection, Path]:
    """zotero.sqlite and its write-ahead log copied together until two reads agree, then opened from the copy."""
    folder = Path(tempfile.mkdtemp(prefix="rr-copies-"))
    names = [n for n in ("zotero.sqlite", "zotero.sqlite-wal") if (data / n).exists()]
    if "zotero.sqlite" not in names:
        raise FileNotFoundError(data / "zotero.sqlite")
    for _ in range(5):
        before = [(data / n).stat().st_mtime_ns for n in names]
        for n in names:
            shutil.copy2(data / n, folder / n)
        if before == [(data / n).stat().st_mtime_ns for n in names]:
            break
        time.sleep(0.5)
    return sqlite3.connect(folder / "zotero.sqlite"), folder


def load_items(database: sqlite3.Connection) -> list[Item]:
    """Every top-level item in the personal library that is not in the trash."""
    skip = {row[0] for row in database.execute(f"SELECT itemTypeID FROM itemTypes WHERE typeName IN ({','.join('?' * len(SKIP_TYPES))})", SKIP_TYPES)}
    deleted = {row[0] for row in database.execute("SELECT itemID FROM deletedItems")}
    personal = None
    if database.execute("SELECT 1 FROM sqlite_master WHERE name = 'libraries'").fetchone():
        row = database.execute("SELECT libraryID FROM libraries WHERE type = 'user'").fetchone()
        personal = row[0] if row else None
    kinds = dict(database.execute("SELECT itemTypeID, typeName FROM itemTypes"))
    columns = {row[1] for row in database.execute("PRAGMA table_info(items)")}
    library = ", libraryID" if "libraryID" in columns else ", NULL"
    items: dict[int, Item] = {}
    for item_id, type_id, key, added, library_id in database.execute(f"SELECT itemID, itemTypeID, key, dateAdded{library} FROM items"):
        if item_id in deleted or type_id in skip or (personal is not None and library_id not in (None, personal)):
            continue
        items[item_id] = Item(key=key, added=added, kind=kinds.get(type_id, ""))
    marks = ",".join("?" * len(FIELDS))
    for item_id, name, value in database.execute(
            f"""SELECT d.itemID, f.fieldName, v.value FROM itemData d JOIN fields f ON f.fieldID = d.fieldID
                JOIN itemDataValues v ON v.valueID = d.valueID WHERE f.fieldName IN ({marks})""", FIELDS):
        item = items.get(item_id)
        if item is None:
            continue
        value = str(value)
        if name == "title":
            item.title = value
        elif name == "DOI":
            item.doi = plain_doi(value)
        elif name == "date":
            item.year = year_of(value)
        elif name == "citationKey":
            item.cite_key = value
        elif name == "extra" and not item.doi:
            found = re.search(r"^DOI:\s*(\S+)", value, re.I | re.M)
            item.doi = plain_doi(found.group(1)) if found else ""
        elif name in NUMBER_FIELDS:
            item.number = plain(value)
    for item_id, last in database.execute(
            """SELECT ic.itemID, c.lastName FROM itemCreators ic JOIN creators c ON c.creatorID = ic.creatorID
               WHERE ic.orderIndex = 0"""):
        if item_id in items:
            items[item_id].author = plain(last or "")
    for parent, count in database.execute(
            "SELECT parentItemID, count(*) FROM itemAttachments WHERE contentType = 'application/pdf' AND itemID NOT IN (SELECT itemID FROM deletedItems) GROUP BY parentItemID"):
        if parent in items:
            items[parent].pdfs = count
    for item_id, name in database.execute("SELECT ci.itemID, c.collectionName FROM collectionItems ci JOIN collections c ON c.collectionID = ci.collectionID"):
        if item_id in items:
            items[item_id].collections.append(name)
    return list(items.values())


def same_paper(a: Item, b: Item) -> str | None:
    """Why a and b are one paper, or None when they are not."""
    if a.number and b.number and a.number != b.number:
        return None
    if a.doi and b.doi:
        return "same DOI" if a.doi == b.doi else None
    if len(a.plain_title) < MIN_TITLE or a.plain_title != b.plain_title:
        return None
    if {a.kind, b.kind} & EDITIONS and not (a.number and a.number == b.number):
        return None
    if a.kind != b.kind and "webpage" not in (a.kind, b.kind):
        return None
    if a.author and b.author and a.author != b.author:
        return None
    if a.year and b.year and abs(a.year - b.year) > 1:
        return None
    return "same title"


def keeper_order(item: Item) -> tuple[bool, str]:
    """The older proper item keeps its key; a saved web page never keeps the record."""
    return (item.kind == "webpage", item.added)


def find_copies(items: list[Item], since: str) -> list[Group]:
    """Groups of one paper in which at least one item was added at or after `since` (UTC, Zotero's format)."""
    by_doi: dict[str, list[Item]] = {}
    by_title: dict[str, list[Item]] = {}
    for item in items:
        if item.doi:
            by_doi.setdefault(item.doi, []).append(item)
        if len(item.plain_title) >= MIN_TITLE:
            by_title.setdefault(item.plain_title, []).append(item)
    parent: dict[str, str] = {}

    def root(key: str) -> str:
        while parent.get(key, key) != key:
            key = parent[key]
        return key

    reasons: dict[frozenset[str], str] = {}
    lookup = {item.key: item for item in items}
    for new in (item for item in items if item.added >= since):
        near = {other.key: other for other in [*by_doi.get(new.doi, []), *by_title.get(new.plain_title, [])]}
        for other in near.values():
            if other.key == new.key:
                continue
            reason = same_paper(new, other)
            if reason:
                parent[root(new.key)] = root(other.key)
                reasons[frozenset((new.key, other.key))] = reason
    members: dict[str, list[Item]] = {}
    for key in {k for pair in reasons for k in pair}:
        members.setdefault(root(key), []).append(lookup[key])
    groups = []
    for group in members.values():
        group.sort(key=keeper_order)
        keeper, rest = group[0], group[1:]
        copies = [item for item in rest if same_paper(keeper, item)]
        if not copies or not any(item.added >= since for item in group):
            continue
        why = {same_paper(keeper, item) for item in copies}
        groups.append(Group(keeper, copies, "same DOI" if why == {"same DOI"} else ", ".join(sorted(why))))
    groups.sort(key=lambda g: g.keeper.title.casefold())
    return groups


def since_days(days: float, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def scan(data: Path, days: float | None) -> list[Group]:
    database, folder = snapshot(data)
    try:
        return find_copies(load_items(database), since_days(days) if days is not None else "")
    finally:
        database.close()
        shutil.rmtree(folder, ignore_errors=True)


def short(text: str, limit: int = 80) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def report(groups: list[Group]) -> str:
    lines = []
    for group in groups:
        keep = group.keeper
        lines.append(f"{short(keep.title)} ({keep.year or 'no year'})")
        lines.append(f"  keep   {keep.key}  key {keep.cite_key or '-'}  added {keep.added[:10]}  PDFs {keep.pdfs}")
        for copy in group.copies:
            lines.append(f"  merge  {copy.key}  key {copy.cite_key or '-'}  added {copy.added[:10]}  PDFs {copy.pdfs}  ({group.reason})")
    return "\n".join(lines)


def zotero_cli(arguments: list[str]) -> tuple[bool, str]:
    done = subprocess.run(["zotero-cli", *arguments], capture_output=True, text=True, encoding="utf-8", errors="replace")
    text = (done.stdout + done.stderr).strip()
    return done.returncode == 0 and "merge complete" in text.casefold(), text


def merge(groups: list[Group], log: Path, run: Callable[[list[str]], tuple[bool, str]] | None = None) -> list[tuple[Group, bool, str]]:
    """Each copy into its keeper, one zotero-cli call per group, every result written to the log."""
    run = run or zotero_cli
    results = []
    log.parent.mkdir(parents=True, exist_ok=True)
    for group in groups:
        ok, text = run(["duplicates", "merge", "--keeper-key", group.keeper.key, "--duplicate-keys", ",".join(c.key for c in group.copies)])
        results.append((group, ok, text))
        entry = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "keeper": group.keeper.key,
                 "copies": [c.key for c in group.copies], "reason": group.reason, "ok": ok}
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")
    return results


def main(config: dict, days: float | None, do_merge: bool) -> int:
    data = Path(config.get("zotero_data") or "")
    if not (data / "zotero.sqlite").exists():
        print(f"no zotero.sqlite in {data}; run setup first", file=sys.stderr)
        return 1
    groups = scan(data, days)
    span = "in the whole library" if days is None else f"among items added in the last {days:g} days"
    if not groups:
        print(f"No papers saved twice {span}.")
        return 0
    count = sum(len(g.copies) for g in groups)
    print(f"{count} {'copy' if count == 1 else 'copies'} of {len(groups)} {'paper' if len(groups) == 1 else 'papers'} {span}:\n")
    print(report(groups))
    if not do_merge:
        print("\nNothing changed. Add --merge to merge each copy into the item marked keep (copies go to Zotero's trash).")
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import approvals
    root = Path(config["root"])
    backup = approvals.daily_backup(root, str(data))
    print(f"\nBackup: {backup}")
    failed = 0
    for group, ok, text in merge(groups, root / "index" / "copies.jsonl"):
        failed += not ok
        print(f"{'merged' if ok else 'FAILED'} {', '.join(c.key for c in group.copies)} into {group.keeper.key}" + ("" if ok else f": {short(text, 200)}"))
    return 1 if failed else 0
