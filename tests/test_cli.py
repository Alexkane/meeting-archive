"""End-to-end CLI tests."""
from meeting_archive.cli import main


def test_import_search_export_status(tmp_path, jamie_csv, capsys):
    db = str(tmp_path / "a.db")
    assert main(["--db", db, "import-jamie", str(jamie_csv), "--incomplete", "lock00000001"]) == 0
    assert "3 new" in capsys.readouterr().out
    assert main(["--db", db, "search", "roadmap"]) == 0
    assert "Quarterly planning" in capsys.readouterr().out
    assert main(["--db", db, "export-markdown", str(tmp_path / "md")]) == 0
    files = sorted(p.name for p in (tmp_path / "md").iterdir())
    assert len(files) == 3 and all(f.endswith(".md") for f in files)
    locked = next(p for p in (tmp_path / "md").iterdir() if "Locked" in p.name).read_text()
    assert "incomplete: true" in locked
    # Jamie isn't watched; Granola is watched by default and has never synced.
    assert main(["--db", db, "status", "--watch"]) == 0
    capsys.readouterr()
    assert main(["--db", db, "status"]) == 1
    assert "granola: never synced" in capsys.readouterr().out


def test_status_flags_stale_watched_source(tmp_path, jamie_csv, capsys):
    db = str(tmp_path / "a.db")
    main(["--db", db, "import-jamie", str(jamie_csv)])
    import sqlite3
    sqlite3.connect(db).execute("UPDATE sync_runs SET started_at='2020-01-01T00:00:00+00:00'").connection.commit()
    assert main(["--db", db, "status", "--watch", "jamie"]) == 1
    assert "WARNING" in capsys.readouterr().out


def test_sync_granola_requires_key(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GRANOLA_API_KEY", raising=False)
    assert main(["--db", str(tmp_path / "a.db"), "sync-granola"]) == 2


def test_status_reports_source_with_no_meetings(tmp_path, capsys):
    """A source that synced fine but found nothing must still be listed and healthy."""
    from meeting_archive.store import Store
    db = tmp_path / "a.db"
    Store(db).sync("granola", [])
    assert main(["--db", str(db), "status"]) == 0
    assert "granola: 0 meetings" in capsys.readouterr().out
