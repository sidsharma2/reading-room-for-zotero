"""copies.py: which items are one paper saved twice, which are not, and what a merge sends to zotero-cli."""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import copies as cp  # noqa: E402
import reading_room as kit  # noqa: E402

NOW = datetime.now(timezone.utc)
RECENT = (NOW - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")
OLD = "2026-05-17 19:21:00"
OLDER = "2025-01-02 10:00:00"
TYPES = ["journalArticle", "conferencePaper", "webpage", "standard", "report", "attachment", "note", "annotation"]
FIELD_NAMES = ["title", "DOI", "date", "extra", "citationKey", "number", "reportNumber"]


def library(folder: Path, rows: list[dict]) -> Path:
    """A zotero.sqlite with only the tables copies.py reads."""
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "zotero.sqlite")
    db.executescript("""
        CREATE TABLE libraries (libraryID INTEGER PRIMARY KEY, type TEXT);
        CREATE TABLE itemTypes (itemTypeID INTEGER PRIMARY KEY, typeName TEXT);
        CREATE TABLE items (itemID INTEGER PRIMARY KEY, itemTypeID INT, key TEXT, dateAdded TEXT, libraryID INT);
        CREATE TABLE fields (fieldID INTEGER PRIMARY KEY, fieldName TEXT);
        CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value);
        CREATE TABLE itemData (itemID INT, fieldID INT, valueID INT);
        CREATE TABLE creators (creatorID INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT);
        CREATE TABLE itemCreators (itemID INT, creatorID INT, creatorTypeID INT, orderIndex INT);
        CREATE TABLE deletedItems (itemID INTEGER PRIMARY KEY);
        CREATE TABLE itemAttachments (itemID INTEGER PRIMARY KEY, parentItemID INT, contentType TEXT);
        CREATE TABLE collections (collectionID INTEGER PRIMARY KEY, collectionName TEXT, key TEXT);
        CREATE TABLE collectionItems (collectionID INT, itemID INT, orderIndex INT);
    """)
    db.executemany("INSERT INTO libraries VALUES (?, ?)", [(1, "user"), (2, "group")])
    db.executemany("INSERT INTO itemTypes VALUES (?, ?)", list(enumerate(TYPES, 1)))
    db.executemany("INSERT INTO fields VALUES (?, ?)", list(enumerate(FIELD_NAMES, 1)))
    db.execute("INSERT INTO collections VALUES (1, 'Paper', 'COLL0001')")
    next_id = 1
    for row in rows:
        item_id = next_id
        next_id += 1
        db.execute("INSERT INTO items VALUES (?, ?, ?, ?, ?)",
                   (item_id, TYPES.index(row.get("kind", "journalArticle")) + 1, row["key"], row.get("added", OLD), row.get("library", 1)))
        for name in FIELD_NAMES:
            if row.get(name):
                value_id = db.execute("INSERT INTO itemDataValues (value) VALUES (?)", (row[name],)).lastrowid
                db.execute("INSERT INTO itemData VALUES (?, ?, ?)", (item_id, FIELD_NAMES.index(name) + 1, value_id))
        if row.get("author"):
            creator = db.execute("INSERT INTO creators (firstName, lastName) VALUES ('A', ?)", (row["author"],)).lastrowid
            db.execute("INSERT INTO itemCreators VALUES (?, ?, 1, 0)", (item_id, creator))
        if row.get("trashed"):
            db.execute("INSERT INTO deletedItems VALUES (?)", (item_id,))
        for _ in range(row.get("pdfs", 0)):
            attachment = next_id
            next_id += 1
            db.execute("INSERT INTO items VALUES (?, ?, ?, ?, 1)", (attachment, TYPES.index("attachment") + 1, f"ATT{attachment:05d}", row.get("added", OLD)))
            db.execute("INSERT INTO itemAttachments VALUES (?, ?, 'application/pdf')", (attachment, item_id))
        if row.get("in_paper"):
            db.execute("INSERT INTO collectionItems VALUES (1, ?, 0)", (item_id,))
    db.commit()
    db.close()
    return folder


TITLE = "Soot formation in a laboratory flame with three test fuels"


def groups(tmp_path: Path, rows: list[dict], days: float | None = 7) -> list[cp.Group]:
    return cp.scan(library(tmp_path / "Zotero", rows), days)


def test_a_new_copy_with_the_same_doi_merges_into_the_older_item(tmp_path: Path) -> None:
    found = groups(tmp_path, [
        {"key": "OLD00001", "title": TITLE, "DOI": "10.1000/test.2015.001", "citationKey": "doe2015", "added": OLD},
        {"key": "NEW00001", "title": TITLE.upper(), "DOI": "https://doi.org/10.1000/test.2015.001", "added": RECENT, "pdfs": 1},
    ])
    assert len(found) == 1
    assert found[0].keeper.key == "OLD00001" and found[0].keeper.cite_key == "doe2015"
    assert [c.key for c in found[0].copies] == ["NEW00001"] and found[0].copies[0].pdfs == 1
    assert found[0].reason == "same DOI"


def test_a_doi_in_extra_counts(tmp_path: Path) -> None:
    found = groups(tmp_path, [
        {"key": "OLD00001", "kind": "webpage", "title": "Short", "extra": "DOI: 10.1/xyz", "added": RECENT},
        {"key": "NEW00001", "title": "Short", "DOI": "10.1/XYZ", "added": RECENT},
    ])
    assert [(g.keeper.key, [c.key for c in g.copies]) for g in found] == [("NEW00001", ["OLD00001"])]


def test_title_author_and_a_year_apart_make_a_copy(tmp_path: Path) -> None:
    found = groups(tmp_path, [
        {"key": "OLD00001", "title": TITLE, "author": "Doe", "date": "2015-09-02", "added": OLD},
        {"key": "NEW00001", "title": TITLE + ".", "author": "Doe", "date": "2016-01", "DOI": "10.1000/test.2015.001", "added": RECENT},
    ])
    assert len(found) == 1 and found[0].reason == "same title"


@pytest.mark.parametrize("change", [
    {"author": "Someone"},
    {"date": "2019"},
    {"kind": "conferencePaper"},
    {"DOI": "10.9/other"},
])
def test_these_differences_mean_two_papers(tmp_path: Path, change: dict) -> None:
    old = {"key": "OLD00001", "title": TITLE, "author": "Doe", "date": "2015", "DOI": "10.1000/test.2015.001", "added": OLD}
    new = {"key": "NEW00001", "title": TITLE, "author": "Doe", "date": "2015", "added": RECENT, **change}
    if "DOI" not in change:
        old.pop("DOI")
    assert groups(tmp_path, [old, new]) == []


STANDARD = "Standard Specification for an Example Test Fuel"


@pytest.mark.parametrize("new", [
    {"kind": "standard", "number": "X1234-26a"},
    {"kind": "standard"},
    {"kind": "webpage"},
])
def test_a_standard_needs_the_same_number_to_be_a_copy(tmp_path: Path, new: dict) -> None:
    assert groups(tmp_path, [
        {"key": "OLD00001", "kind": "standard", "title": STANDARD, "number": "X1234-25a", "author": "Example Standards Body", "added": OLD},
        {"key": "NEW00001", "title": STANDARD, "author": "Example Standards Body", "added": RECENT, **new},
    ]) == []


def test_the_same_edition_saved_twice_is_a_copy(tmp_path: Path) -> None:
    found = groups(tmp_path, [
        {"key": "OLD00001", "kind": "standard", "title": STANDARD, "number": "X1234-25a", "added": OLD},
        {"key": "NEW00001", "kind": "standard", "title": STANDARD, "number": "X1234-25A", "added": RECENT},
    ])
    assert [g.keeper.key for g in found] == ["OLD00001"]


def test_a_conference_paper_and_its_journal_version_merge_only_on_one_doi(tmp_path: Path) -> None:
    rows = [{"key": "OLD00001", "kind": "journalArticle", "title": TITLE, "author": "Roe", "added": OLD, "DOI": "10.1000/test.conf.41"},
            {"key": "NEW00001", "kind": "conferencePaper", "title": TITLE, "author": "Roe", "added": RECENT, "DOI": "10.1000/test.conf.41"}]
    assert len(groups(tmp_path, rows)) == 1


def test_a_saved_publisher_page_is_a_copy_and_never_the_keeper(tmp_path: Path) -> None:
    found = groups(tmp_path, [
        {"key": "PAGE0001", "kind": "webpage", "title": TITLE + " | Example Journal | Example Publisher", "added": OLDER},
        {"key": "ART00001", "title": TITLE, "author": "Doe", "DOI": "10.1000/test.2008.002", "added": RECENT},
    ])
    assert found[0].keeper.key == "ART00001" and [c.key for c in found[0].copies] == ["PAGE0001"]


def test_three_copies_are_one_group_kept_by_the_oldest(tmp_path: Path) -> None:
    found = groups(tmp_path, [
        {"key": "NEW00002", "title": TITLE, "DOI": "10.1000/test.a", "added": RECENT},
        {"key": "OLD00001", "title": TITLE, "DOI": "10.1000/test.a", "added": OLD, "in_paper": False},
        {"key": "NEW00001", "title": TITLE, "DOI": "10.1000/test.a", "added": RECENT, "in_paper": True},
    ])
    assert len(found) == 1 and found[0].keeper.key == "OLD00001"
    assert sorted(c.key for c in found[0].copies) == ["NEW00001", "NEW00002"]
    assert next(c for c in found[0].copies if c.key == "NEW00001").collections == ["Paper"]


def test_old_pairs_wait_for_all_and_trash_group_libraries_and_short_titles_are_left(tmp_path: Path) -> None:
    rows = [
        {"key": "OLD00001", "title": TITLE, "DOI": "10.5/old", "added": OLDER},
        {"key": "OLD00002", "title": TITLE, "DOI": "10.5/old", "added": OLD},
        {"key": "TRASH001", "title": TITLE, "DOI": "10.5/old", "added": RECENT, "trashed": True},
        {"key": "GROUP001", "title": TITLE, "DOI": "10.5/old", "added": RECENT, "library": 2},
        {"key": "SAF00001", "kind": "webpage", "title": "SAF", "added": RECENT},
        {"key": "SAF00002", "kind": "webpage", "title": "SAF", "added": OLD},
    ]
    assert groups(tmp_path, rows) == []
    found = cp.scan(tmp_path / "Zotero", None)
    assert [(g.keeper.key, [c.key for c in g.copies]) for g in found] == [("OLD00001", ["OLD00002"])]


def test_a_merge_calls_zotero_cli_once_a_group_and_logs_each(tmp_path: Path) -> None:
    found = groups(tmp_path, [
        {"key": "OLD00001", "title": TITLE, "DOI": "10.1/a", "added": OLD},
        {"key": "NEW00001", "title": TITLE, "DOI": "10.1/a", "added": RECENT},
        {"key": "OLD00002", "title": TITLE + " two", "DOI": "10.1/b", "added": OLD},
        {"key": "NEW00002", "title": TITLE + " two", "DOI": "10.1/b", "added": RECENT},
    ])
    calls = []

    def run(arguments: list[str]) -> tuple[bool, str]:
        calls.append(arguments)
        return (arguments[3] == "OLD00001", "Merge complete." if arguments[3] == "OLD00001" else "Error: Zotero is not running")

    log = tmp_path / "index" / "copies.jsonl"
    results = cp.merge(found, log, run)
    assert ["duplicates", "merge", "--keeper-key", "OLD00001", "--duplicate-keys", "NEW00001"] in calls
    assert [ok for _, ok, _ in results].count(True) == 1
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert {(e["keeper"], e["ok"]) for e in entries} == {("OLD00001", True), ("OLD00002", False)}


def test_the_command_reports_without_changing_anything_and_doctor_flags_copies(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    data = library(tmp_path / "Zotero", [
        {"key": "OLD00001", "title": TITLE, "DOI": "10.1/a", "citationKey": "doe2015", "added": OLD},
        {"key": "NEW00001", "title": TITLE, "DOI": "10.1/a", "added": RECENT, "pdfs": 1},
    ])
    monkeypatch.setattr(cp, "zotero_cli", lambda arguments: pytest.fail("report mode must not call zotero-cli"))
    config = {"root": str(tmp_path / "ReadingRoom"), "zotero_data": str(data)}
    assert cp.main(config, 7, False) == 0
    out = capsys.readouterr().out
    assert "1 copy of 1 paper" in out and "keep   OLD00001  key doe2015" in out and "Nothing changed" in out
    rows = kit.check_copies(config)
    assert rows[0][0] is False and "copies --merge" in rows[0][2]
    assert kit.check_copies({"root": str(tmp_path), "zotero_data": str(tmp_path / "none")}) == []


def test_the_merge_takes_the_daily_backup_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    data = library(tmp_path / "Zotero", [
        {"key": "OLD00001", "title": TITLE, "DOI": "10.1/a", "added": OLD},
        {"key": "NEW00001", "title": TITLE, "DOI": "10.1/a", "added": RECENT},
    ])
    seen = []
    monkeypatch.setattr(cp, "zotero_cli", lambda arguments: (seen.append(arguments) or (True, "Merge complete.")))
    root = tmp_path / "ReadingRoom"
    assert cp.main({"root": str(root), "zotero_data": str(data)}, 7, True) == 0
    assert list((root / "backups").glob("zotero-*.sqlite")) and seen
    assert "merged NEW00001 into OLD00001" in capsys.readouterr().out
