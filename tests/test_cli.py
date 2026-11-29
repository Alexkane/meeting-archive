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
    # An empty service name means "don't look in the Keychain". Without it this
    # test finds the developer's real key on a Mac that has one, and syncs
    # their real Granola account into the temp database.
    assert main(["--db", str(tmp_path / "a.db"), "sync-granola", "--keychain-service", ""]) == 2


def test_status_reports_source_with_no_meetings(tmp_path, capsys):
    """A source that synced fine but found nothing must still be listed and healthy."""
    from meeting_archive.store import Store
    db = tmp_path / "a.db"
    Store(db).sync("granola", [])
    assert main(["--db", str(db), "status"]) == 0
    assert "granola: 0 meetings" in capsys.readouterr().out


# --- nightly / install-nightly ------------------------------------------------
#
# None of these may reach the real machine: no notification, no launchctl, no
# Keychain, no Granola. `quiet` and `mac` replace the two doors out, and every
# `nightly` call either fakes the Granola source or passes --no-granola.

import os
import plistlib
import subprocess
import sys

import pytest

from meeting_archive import cli, sync
from meeting_archive.adapters.base import MeetingSource
from meeting_archive.store import Meeting

AGENT = "Library/LaunchAgents/com.meeting-archive.nightly.plist"


class FakeGranola(MeetingSource):
    """A Granola stand-in that has one note, or is down."""
    name = "granola"

    def __init__(self, down=False):
        self.down = down

    def meetings(self, since=None):
        if self.down:
            raise RuntimeError("provider unavailable")
        yield Meeting(source="granola", source_id="not_1", title="Kickoff",
                      start_utc="2026-12-01T15:00:00Z", raw={"t": 1})


@pytest.fixture
def quiet(monkeypatch):
    """Collect notifications instead of showing them."""
    sent = []
    monkeypatch.setattr(cli, "notify", sent.append)
    return sent


@pytest.fixture
def mac(tmp_path, monkeypatch):
    """A pretend Mac: a temp home folder and a recording launchctl that succeeds."""
    calls = []
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(cli, "_launchctl", lambda *a: calls.append(a) or 0)
    # True in CI, where the package is installed; forced here so the tests also
    # run from a bare checkout (PYTHONPATH=src). The check itself is tested below.
    monkeypatch.setattr(cli, "_installed_for", lambda python: True)
    return calls


def test_nightly_syncs_backs_up_and_checks_health(tmp_path, monkeypatch, quiet, capsys):
    monkeypatch.setattr(sync, "make_source", lambda name, service=None: FakeGranola())
    db, backups = tmp_path / "a.db", tmp_path / "bk"
    assert main(["--db", str(db), "nightly", "--backup-dir", str(backups)]) == 0
    out = capsys.readouterr().out
    assert "granola: 1 seen, 1 new" in out and "backup written" in out
    assert len(list(backups.glob("a-*.db.gz"))) == 1
    assert quiet == []                                  # a good night says nothing


def test_nightly_still_backs_up_when_granola_is_down(tmp_path, monkeypatch, quiet, jamie_csv):
    monkeypatch.setattr(sync, "make_source", lambda name, service=None: FakeGranola(down=True))
    db, backups = tmp_path / "a.db", tmp_path / "bk"
    main(["--db", str(db), "import-jamie", str(jamie_csv)])
    assert main(["--db", str(db), "nightly", "--backup-dir", str(backups)]) == 1
    assert len(list(backups.glob("a-*.db.gz"))) == 1    # the outage didn't cost the backup
    assert quiet[0] == "Granola sync failed: provider unavailable"
    assert "hasn't synced recently" in quiet[1] and len(quiet) == 2


def test_nightly_says_so_when_there_is_no_key(tmp_path, monkeypatch, quiet):
    monkeypatch.delenv("GRANOLA_API_KEY", raising=False)
    # An empty service name means "don't look in the Keychain", so this can't find a real key.
    assert main(["--db", str(tmp_path / "a.db"), "nightly", "--keychain-service", ""]) == 1
    assert "no Granola API key" in quiet[0]


def test_nightly_without_granola_expects_no_sync(tmp_path, quiet, jamie_csv, capsys):
    db, backups = tmp_path / "a.db", tmp_path / "bk"
    main(["--db", str(db), "import-jamie", str(jamie_csv)])
    assert main(["--db", str(db), "nightly", "--no-granola", "--backup-dir", str(backups)]) == 0
    assert quiet == [] and "never synced" not in capsys.readouterr().out
    assert len(list(backups.glob("a-*.db.gz"))) == 1


def test_nightly_reports_a_failed_backup(tmp_path, quiet):
    not_a_folder = tmp_path / "file"
    not_a_folder.write_text("x")
    assert main(["--db", str(tmp_path / "a.db"), "nightly", "--no-granola", "--backup-dir", str(not_a_folder)]) == 1
    assert len(quiet) == 1 and quiet[0].startswith("backup failed")


def test_install_nightly_writes_and_loads_the_agent(tmp_path, mac, capsys):
    db, backups = tmp_path / "a.db", tmp_path / "Drive" / "backups"
    backups.mkdir(parents=True)
    assert main(["--db", str(db), "install-nightly", "--backup-dir", str(backups), "--run-now"]) == 0

    path = tmp_path / "home" / AGENT
    plist = plistlib.loads(path.read_bytes())
    assert plist["Label"] == "com.meeting-archive.nightly"          # the macOS app looks for this name
    assert plist["StartCalendarInterval"] == {"Hour": 3, "Minute": 17}
    assert plist["StandardOutPath"] == str(tmp_path / "home/Library/Logs/meeting-archive.log")
    # It runs this interpreter, with every path absolute: launchd has no shell, no PATH and no cwd.
    command = plist["ProgramArguments"]
    # Through /bin/sh, which checks the interpreter still exists before running it.
    assert command[:3] == ["/bin/sh", "-c", cli.NIGHTLY_WRAPPER]
    command = command[3:]
    assert command[:3] == [sys.executable, "-m", "meeting_archive.cli"]
    # ...and what it runs is a command this CLI really accepts.
    parsed = cli.build_parser().parse_args(command[3:])
    assert parsed.func is cli.cmd_nightly
    assert (parsed.db, parsed.backup_dir) == (str(db.resolve()), str(backups.resolve()))

    domain = f"gui/{os.getuid()}"
    assert mac == [("bootout", f"{domain}/com.meeting-archive.nightly"),   # replace a loaded older one
                   ("enable", f"{domain}/com.meeting-archive.nightly"),    # undo the Mac app's "Turn It Off"
                   ("bootstrap", domain, str(path)),
                   ("kickstart", f"{domain}/com.meeting-archive.nightly")]
    assert "03:17" in capsys.readouterr().out


def test_the_scheduled_command_really_runs(tmp_path, mac, jamie_csv):
    """Run exactly what launchd would run, as a separate process, and check it did the job."""
    db, backups = tmp_path / "a.db", tmp_path / "bk"
    backups.mkdir()
    main(["--db", str(db), "import-jamie", str(jamie_csv)])
    assert main(["--db", str(db), "install-nightly", "--no-granola", "--backup-dir", str(backups),
                 "--hour", "23", "--minute", "5"]) == 0
    plist = plistlib.loads((tmp_path / "home" / AGENT).read_bytes())
    assert plist["StartCalendarInterval"] == {"Hour": 23, "Minute": 5}
    # cwd "/" as under launchd. The package's folder is put on the path so this
    # also passes from a checkout that isn't installed.
    env = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__)))}
    done = subprocess.run(plist["ProgramArguments"], capture_output=True, text=True, cwd="/", env=env)
    assert done.returncode == 0, done.stderr
    assert "jamie: 3 meetings" in done.stdout
    assert len(list(backups.glob("a-*.db.gz"))) == 1


def test_install_nightly_refuses_a_backup_folder_that_does_not_exist(tmp_path, mac, capsys):
    # A mistyped cloud-drive path must not quietly become a local folder nothing syncs.
    assert main(["--db", str(tmp_path / "a.db"), "install-nightly", "--backup-dir", str(tmp_path / "Driev")]) == 2
    assert "not a folder" in capsys.readouterr().err
    assert not (tmp_path / "home" / AGENT).exists() and mac == []
    assert not (tmp_path / "Driev").exists()


def test_install_nightly_refuses_when_the_job_could_not_import_the_package(tmp_path, mac, monkeypatch, capsys):
    # e.g. run from a source checkout via PYTHONPATH: it would schedule, then fail every night.
    monkeypatch.setattr(cli, "_installed_for", lambda python: False)
    assert main(["--db", str(tmp_path / "a.db"), "install-nightly", "--no-granola"]) == 2
    assert "isn't installed" in capsys.readouterr().err
    assert not (tmp_path / "home" / AGENT).exists() and mac == []


def test_installed_for_ignores_pythonpath_and_cwd(monkeypatch):
    assert cli._installed_for("/nonexistent/python") is False
    # A package reachable only through PYTHONPATH doesn't count: launchd won't have it.
    seen = {}
    def fake_run(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setenv("PYTHONPATH", "/somewhere/src")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cli._installed_for(sys.executable) is True
    assert "PYTHONPATH" not in seen["env"] and seen["cwd"] == "/"


def test_install_nightly_says_when_launchd_refuses(tmp_path, mac, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_launchctl", lambda *a: 5 if a[0] == "bootstrap" else 0)
    assert main(["--db", str(tmp_path / "a.db"), "install-nightly", "--no-granola"]) == 1
    assert "launchctl bootstrap" in capsys.readouterr().err


def test_install_nightly_is_macos_only(tmp_path, mac, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    assert main(["--db", str(tmp_path / "a.db"), "install-nightly"]) == 2
    assert "cron" in capsys.readouterr().err                         # says what to do instead
    assert not (tmp_path / "home" / AGENT).exists() and mac == []


def test_uninstall_nightly_removes_the_agent_and_nothing_else(tmp_path, mac, jamie_csv, capsys):
    db = tmp_path / "a.db"
    main(["--db", str(db), "import-jamie", str(jamie_csv)])
    main(["--db", str(db), "install-nightly", "--no-granola"])
    del mac[:]
    assert main(["--db", str(db), "uninstall-nightly"]) == 0
    assert not (tmp_path / "home" / AGENT).exists()
    assert mac == [("bootout", f"gui/{os.getuid()}/com.meeting-archive.nightly")]
    assert db.exists()                                               # the archive is untouched
    capsys.readouterr()
    assert main(["--db", str(db), "uninstall-nightly"]) == 0
    assert "no nightly job was installed" in capsys.readouterr().out


def test_notify_passes_the_message_as_data_not_script(monkeypatch, capsys):
    """An error text with quotes in it must not become part of the AppleScript."""
    ran = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: ran.append(argv))
    nasty = 'failed: "x" & do shell script "rm -rf ~"'
    cli.notify(nasty)
    assert ran[0][0] == "osascript" and ran[0][-1] == nasty          # the last argument, verbatim
    assert not any(nasty in part for part in ran[0][:-1])            # never inside the script itself
    assert nasty in capsys.readouterr().err                          # and always in the log


def test_a_scheduled_job_whose_python_is_gone_says_so(tmp_path, mac):
    """`brew upgrade` leaves pipx's interpreter a dangling link. launchd could not start
    the job at all, so nothing was logged and nothing notified: the job failed in silence."""
    assert main(["--db", str(tmp_path / "a.db"), "install-nightly", "--no-granola"]) == 0
    command = plistlib.loads((tmp_path / "home" / AGENT).read_bytes())["ProgramArguments"]
    gone = tmp_path / "venv-python"
    gone.symlink_to(tmp_path / "python3.12-that-was-upgraded-away")
    command[3] = str(gone)
    # PATH is emptied of osascript's folder only by using a fake one: never post a real notification.
    wrapper = command[2].replace("/usr/bin/osascript", "/usr/bin/true")
    done = subprocess.run([*command[:2], wrapper, *command[3:]], capture_output=True, text=True, cwd="/")
    assert done.returncode == 78
    assert "is missing" in done.stderr and "install-nightly" in done.stderr


def test_restore_command_puts_a_backup_back_and_keeps_what_was_there(tmp_path, jamie_csv, capsys):
    db, backups = tmp_path / "a.db", tmp_path / "bk"
    main(["--db", str(db), "import-jamie", str(jamie_csv)])
    main(["--db", str(db), "backup", str(backups)])
    snapshot = next(backups.glob("a-*.db.gz"))
    main(["--db", str(db), "import-jamie", str(jamie_csv), "--incomplete", "abc123def456"])
    capsys.readouterr()

    assert main(["--db", str(db), "restore", str(snapshot)]) == 0
    out = capsys.readouterr().out
    assert "restored 3 meetings" in out and "(3 meetings) was kept as" in out
    assert len(list(tmp_path.glob("a-before-restore-*.db"))) == 1

    # Something that is not a backup is refused, in words, and changes nothing.
    wrong = tmp_path / "notes.db"
    wrong.write_text("not a database")
    assert main(["--db", str(db), "restore", str(wrong)]) == 1
    assert "nothing was changed" in capsys.readouterr().err
    assert main(["--db", str(db), "restore", str(tmp_path / "missing.db.gz")]) == 1


def test_incomplete_marks_a_meeting_that_was_already_imported(tmp_path, jamie_csv, capsys):
    db = tmp_path / "a.db"
    main(["--db", str(db), "import-jamie", str(jamie_csv)])
    main(["--db", str(db), "import-jamie", str(jamie_csv), "--incomplete", "abc123def456"])
    assert "1 marked incomplete" in capsys.readouterr().out
    main(["--db", str(db), "status", "--watch"])
    assert "(1 incomplete)" in capsys.readouterr().out


def test_a_database_that_is_not_an_archive_is_refused_without_a_traceback(tmp_path, capsys):
    import sqlite3
    other = tmp_path / "photos.db"
    con = sqlite3.connect(other)
    con.execute("CREATE TABLE albums (name)")
    con.commit()
    con.close()
    before = other.read_bytes()
    assert main(["--db", str(other), "status"]) == 2
    assert "not a meeting archive" in capsys.readouterr().err
    assert other.read_bytes() == before
