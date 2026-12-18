"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shutil
import sqlite3
import pytest
from _promise_live import Install, LIB


def _knowledge_fixture(tmp_path):
    i = Install(tmp_path)
    s = i.repo("0-personal")
    z = s / "3-knowledge/zettel"
    z.mkdir(parents=True)
    (z / "A.md").write_text("# A\nPlain note linking [[B]].\n")
    (z / "B.md").write_text("# B\nAnother plain note.\n")
    (s / "org/inbox.org").write_text("* TODO Read the notes\n")
    return i, s


def _index(i):
    i.process([sys.executable, LIB / "zettel_db.py", "init", "--space", "personal"])
    i.process(
        [sys.executable, LIB / "zettel_processor.py", "--scan", "--space", "personal"]
    )


def _paths(db):
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as con:
        return {r[0] for r in con.execute("SELECT path FROM files")}


def _missing(db, space):
    return [
        p
        for p in _paths(db)
        if not (Path(p) if Path(p).is_absolute() else space / p).exists()
    ]


def test_knowledge_index_is_disposable_and_rebuilt_from_plain_files(tmp_path):
    i, s = _knowledge_fixture(tmp_path)
    _index(i)
    db = s / ".datacore/knowledge.db"
    before = _paths(db)
    assert before and not _missing(db, s)
    db.unlink()  # only this disposable fixture database
    _index(i)
    assert _paths(db) == before, (
        "rebuilding the index changed or lost note/task content"
    )
    assert not _missing(db, s)


def test_orphan_content_in_index_is_detected(tmp_path):
    i, s = _knowledge_fixture(tmp_path)
    _index(i)
    db = s / ".datacore/knowledge.db"
    with sqlite3.connect(db) as con:
        cols = [r[1] for r in con.execute("PRAGMA table_info(files)")]
        row = dict(zip(cols, con.execute("SELECT * FROM files LIMIT 1").fetchone()))
        row.pop("id", None)
        row["path"] = str(s / "Only in the database.md")
        con.execute(
            f"INSERT INTO files ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
            list(row.values()),
        )
    assert _missing(db, s), "judge missed database-only content"


@pytest.mark.production
def test_installed_space_databases_hold_no_unpublished_pending_content():
    dbs = list(LIB.parents[1].glob("[0-9]*-*/.datacore/knowledge.db"))
    assert dbs, (
        "installed knowledge databases unavailable: pending-only content not verified"
    )
    problems = []
    for db in dbs:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as con:
            tables = {
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "pending_writes" in tables:
                n = con.execute(
                    "SELECT count(*) FROM pending_writes WHERE status='pending'"
                ).fetchone()[0]
                if n:
                    problems.append((db.parent.parent.name, n))
    assert not problems, problems


def test_fresh_process_rebuilds_readable_tasks_without_a_database(tmp_path):
    i = Install(tmp_path)
    a = i.repo("1-one")
    b = i.repo("2-rebuilt")
    tid = i.add(a, "Readable task", body="Readable task notes")
    i.ledger(a, "set", tid, "priority=A")
    shutil.copytree(a / "ledger", b / "ledger")
    assert i.state(a) == i.state(b)
    output = i.ledger(b, "print").stdout
    assert "Readable task" in output and "Readable task notes" in output
    assert not list(b.rglob("*.db")) and not list(b.rglob("*.sqlite"))
