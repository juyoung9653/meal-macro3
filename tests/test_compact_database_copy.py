from dataclasses import replace
from uuid import uuid4

import apsw
import pytest

from src.domain.revisions import AuditChange, ChangeOperation, RevisionRecord, RevisionSource
from src.storage.database_credentials import CredentialUnlockError, credential_path_for
from src.storage.database_session import DatabaseSession
from src.storage.migrations import COMPACT_SCHEMA_VERSION
from tests.test_encrypted_database import _record
from tests.test_database_backup import _document_run


def test_convert_preserves_import_history_documents_and_independent_backup(tmp_path):
    old, new = tmp_path / "old.sqlite3", tmp_path / "new.sqlite3"
    old_backup = tmp_path / "backups"
    old_backup.mkdir()
    first = _record()
    with DatabaseSession.create(old, "test", backup_directory=old_backup) as source:
        assert source.append_revision(first).succeeded
        run = replace(_document_run(), source_revision_id=first.metadata.revision_id,
                      source_revision_display_code=source.database.revision_display_code(first.metadata.revision_id))
        assert source.append_document_run(run).succeeded
        old_replica = source.backup_now().path
        original = {p: p.read_bytes() for p in (old, credential_path_for(old), old_replica, credential_path_for(old_replica))}
        new_backup = source.create_compact_copy(new, "test")
        original_record = source.database.revision(first.metadata.revision_id)
        original_roster = source.database.current_roster()
    with DatabaseSession.open(new, "test", backup_directory=new_backup) as converted:
        assert converted.database.schema_version == COMPACT_SCHEMA_VERSION
        assert converted.database.current_roster() == original_roster
        assert converted.database.revision(first.metadata.revision_id) == original_record
        assert converted.database.document_run(run.run_id) == run
        metadata = replace(first.metadata, revision_id=uuid4(), parent_revision_id=first.metadata.revision_id,
                           source=RevisionSource.UI)
        entity_id = uuid4()
        state = {"note": "시험 줄\n다음 줄", "optional": None}
        change = AuditChange("example", entity_id, ChangeOperation.INSERT, None, state)
        assert converted.append_revision(RevisionRecord(metadata, (change,))).succeeded
        metadata = replace(metadata, revision_id=uuid4(), parent_revision_id=metadata.revision_id)
        deletion = AuditChange("example", entity_id, ChangeOperation.DELETE, state, None)
        result = converted.append_revision(RevisionRecord(metadata, (deletion,)))
        assert result.succeeded
        with pytest.raises(apsw.ConstraintError):
            converted.database._require_connection().execute("DELETE FROM audit_change")
    with DatabaseSession.restore_and_open_with_user_password(result.record.path, tmp_path / "restored.sqlite3", "test") as restored:
        assert restored.database.revision(metadata.revision_id).changes == (deletion,)
        assert restored.database.revision(first.metadata.revision_id) == original_record
        assert restored.database.document_run(run.run_id) == run
    assert all(p.read_bytes() == data for p, data in original.items())


def test_conversion_errors_preserve_source_and_existing_destinations(tmp_path):
    target = tmp_path / "copy.sqlite3"
    with DatabaseSession.create(tmp_path / "old.sqlite3", "test") as source:
        with pytest.raises(CredentialUnlockError):
            source.create_compact_copy(target, "wrong")
        assert not target.exists() and not credential_path_for(target).exists()
        target.write_bytes(b"existing")
        with pytest.raises(FileExistsError):
            source.create_compact_copy(target, "test")
        assert target.read_bytes() == b"existing"
        assert source.database.schema_version == 12


def test_compact_snapshots_match_original_order_and_revision_cutoff(tmp_path):
    ids = [uuid4() for _ in range(3)]
    insert, update, delete = ChangeOperation.INSERT, ChangeOperation.UPDATE, ChangeOperation.DELETE
    changes = [
        (AuditChange("z", ids[0], insert, None, {"n": 1}), AuditChange("a", ids[1], insert, None, {"n": 2})),
        (AuditChange("a", ids[1], update, {"n": 2}, {"n": 4}), AuditChange("a", ids[2], insert, None, {"n": 3})),
        (AuditChange("z", ids[0], delete, {"n": 1}, None),),
    ]
    with DatabaseSession.create(tmp_path / "legacy.sqlite3", "test") as old:
        parent = None
        revision_ids = []
        for group in changes:
            metadata = replace(_record().metadata, revision_id=uuid4(), parent_revision_id=parent,
                               source=RevisionSource.UI)
            old.database.append_revision(RevisionRecord(metadata, group))
            parent = metadata.revision_id
            revision_ids.append(parent)
        target = tmp_path / "compact.sqlite3"
        old.create_compact_copy(target, "test")
        with DatabaseSession.open(target, "test") as new:
            for revision in revision_ids:
                for kinds in (None, ("a",), ("a", "z"), (), ("missing",)):
                    def snapshot(db):
                        state = db.snapshot(revision) if kinds is None else db.snapshot_for_kinds(revision, kinds)
                        return tuple(state.entities.items())

                    assert snapshot(new.database) == snapshot(old.database)
