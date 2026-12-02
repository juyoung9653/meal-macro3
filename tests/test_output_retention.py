"""Retention is month-based, opt-out capable and confined to output files."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from datetime import datetime, timezone
from pathlib import Path
import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QDialog, QWidget
from src.services.output_retention import cleanup_output_files, retention_cutoff
from src.desktop_v2.portable_settings import DesktopStorageSettings
from src.desktop_v2.output_retention import OutputRetentionDialog, OutputCleanupScheduler


def make_file(path, when):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("test", encoding="utf-8")
    os.utime(path, (when.timestamp(), when.timestamp()))
    return path


def test_month_boundary_recursive_files_and_disabled_cleanup(tmp_path):
    now = datetime(2026, 3, 31, 12, tzinfo=timezone.utc)
    cutoff = datetime(2026, 2, 28, 12, tzinfo=timezone.utc)
    assert retention_cutoff(now, 1) == cutoff
    old = make_file(tmp_path / "output/sub/old.xlsx", cutoff)
    fresh = make_file(tmp_path / "output/new.xlsx", now)
    outside = make_file(tmp_path / "elsewhere/old.xlsx", cutoff)
    assert cleanup_output_files(tmp_path, 0, now=now).deleted == ()
    assert old.exists()
    result = cleanup_output_files(tmp_path, 1, now=now)
    assert result.deleted == (old,) and result.failed == ()
    assert fresh.exists() and outside.exists() and old.parent.is_dir()
    assert cleanup_output_files(tmp_path, 1, now=now).deleted == ()


def test_linked_directories_and_delete_failures_are_preserved(tmp_path, monkeypatch):
    from src.services import output_retention as module
    now = datetime(2026, 10, 27, tzinfo=timezone.utc)
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    protected = make_file(tmp_path / "output/link/external.xlsx", old)
    locked = make_file(tmp_path / "output/locked.xlsx", old)
    normal = make_file(tmp_path / "output/old.xlsx", old)
    original_linked = module._linked
    monkeypatch.setattr(module, "_linked", lambda path: path.name == "link" or original_linked(path))
    original_unlink = Path.unlink
    def unlink(path, *args, **kwargs):
        if path == locked:
            raise PermissionError("locked")
        return original_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", unlink)
    result = cleanup_output_files(tmp_path, 1, now=now)
    assert result.deleted == (normal,) and result.failed == (locked,)
    assert protected.exists() and locked.exists()
    monkeypatch.setattr(module, "_linked", lambda path: path.name == "output")
    assert cleanup_output_files(tmp_path, 1, now=now).deleted == ()


def test_cleanup_preserves_operating_files_and_backups_in_output(tmp_path):
    from uuid import uuid4

    from src.storage.database_credentials import credential_path_for
    from src.storage.database_session import DatabaseSession
    from tests.test_encrypted_database import _roster_record, _roster_snapshot

    now = datetime(2026, 3, 31, tzinfo=timezone.utc)
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    output = tmp_path / "output"
    shared = output / "shared"
    backup_directory = output / "backups"
    shared.mkdir(parents=True)
    backup_directory.mkdir()
    database_path = shared / "operating.custom"
    roster = _roster_snapshot(uuid4())
    with DatabaseSession.create(database_path, "test-password", backup_directory=backup_directory) as session:
        result = session.append_revision(_roster_record(roster))
        assert result.succeeded, result.error
        backup = result.record
    protected = (
        database_path, credential_path_for(database_path),
        backup.path, credential_path_for(backup.path),
    )
    for path in protected:
        os.utime(path, (old.timestamp(), old.timestamp()))
    additional = (
        make_file(shared / "operating.custom.lock", old),
        make_file(shared / "detached.custom", old),
        make_file(shared / "detached.custom.credentials.json", old),
        make_file(shared / "detached.custom-journal", old),
        make_file(shared / "detached.custom-wal", old),
        make_file(shared / "detached.custom-shm", old),
        make_file(shared / "detached.SQLITE3", old),
        make_file(backup_directory / "legacy.mealbackup", old),
        make_file(backup_directory / (backup.path.name + ".lock"), old),
    )
    obsolete = (
        make_file(shared / "ordinary.xlsx", old),
        make_file(backup_directory / "ordinary.txt", old),
        make_file(shared / "ordinary.lock", old),
    )
    with DatabaseSession.open(database_path, "test-password") as session:
        result = cleanup_output_files(tmp_path, 1, now=now)
        assert set(result.deleted) == set(obsolete)
        assert result.failed == ()
        assert all(path.is_file() for path in (*protected, *additional))
        assert session.database.current_roster() == roster
    with DatabaseSession.open(database_path, "test-password") as reopened:
        assert reopened.database.current_roster() == roster
    with DatabaseSession.restore_and_open_with_user_password(
        backup.path, tmp_path / "restored.sqlite3", "test-password",
    ) as restored:
        assert restored.database.current_roster() == roster


def test_retention_settings_cancel_save_reopen_and_scheduler(tmp_path):
    app = QApplication.instance() or QApplication([])
    ini = tmp_path / "settings.ini"
    settings = DesktopStorageSettings(QSettings(str(ini), QSettings.Format.IniFormat), base_directory=tmp_path)
    assert settings.output_retention_months == 1
    dialog = OutputRetentionDialog(settings)
    dialog.months.setValue(3)
    dialog.reject()
    assert settings.output_retention_months == 1
    dialog._save()
    assert dialog.result() == QDialog.DialogCode.Accepted
    reopened = DesktopStorageSettings(QSettings(str(ini), QSettings.Format.IniFormat), base_directory=tmp_path)
    assert reopened.output_retention_months == 3
    old = make_file(tmp_path / "output/expired.xlsx", datetime(2000, 1, 1, tzinfo=timezone.utc))
    database_path = make_file(tmp_path / "output/operating", datetime(2000, 1, 1, tzinfo=timezone.utc))
    settings.save_database_path(database_path)
    owner = QWidget()
    scheduler = OutputCleanupScheduler(reopened, owner)
    scheduler.check()
    assert scheduler._future.result(timeout=5).deleted == (old,)
    assert database_path.is_file()
    assert scheduler.timer.interval() == 3600000
    scheduler.stop()
    owner.close()
    settings.save_output_retention_months(0)
    assert settings.output_retention_months == 0
    with pytest.raises(ValueError):
        settings.save_output_retention_months(-1)
