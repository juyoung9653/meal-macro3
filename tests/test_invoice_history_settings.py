"""Persist counting choices and write history into a chosen template column."""

from dataclasses import replace
from datetime import UTC, date, datetime
from uuid import uuid4

import openpyxl
import pytest

from src.domain.invoice_settings import InvoiceSettings, build_invoice_settings_revision, invoice_settings_from_snapshot
from src.domain.projections import roster_entity_states, roster_from_historical_snapshot, status_event_state
from src.domain.revisions import AuditChange, ChangeOperation, EntityRef, HistoricalSnapshot, RevisionActor, RevisionMetadata, RevisionRecord, RevisionSource
from src.domain.roster import InclusiveDateRange, Meal
from src.domain.status import MealStatus, StatusEvent
from src.services.sqlite_document_service import prepare_monthly_document_data
from src.services.document_column_mappings import mapping_editor_spec
from tests.test_sqlite_delivery_report_service import _snapshot


def history_source(status, starts_on, ends_on):
    source, people = _snapshot(meals=(Meal.DINNER,))
    roster = roster_from_historical_snapshot(source)
    roster = replace(roster, persons=(replace(roster.persons[0], profile=replace(roster.persons[0].profile, note="명단의 일반 메모")),))
    entities = dict(source.entities)
    entities.update(roster_entity_states(roster))
    metadata = lambda revision, parent: RevisionMetadata(revision, parent, datetime(2026, 10, 1, tzinfo=UTC), None, RevisionActor("test", "sid"), "합성 검증", RevisionSource.UI)
    original = RevisionRecord(metadata(source.revision_id, None), tuple(
        AuditChange(ref.entity_kind, ref.entity_id, ChangeOperation.INSERT, None, value) for ref, value in entities.items()
    ))
    revision = uuid4()
    event = StatusEvent(uuid4(), revision, people[0], Meal.DINNER, status, InclusiveDateRange(starts_on, ends_on), datetime(2026, 10, 2, tzinfo=UTC))
    state = status_event_state(event)
    entities[EntityRef("status.event", event.event_id)] = state
    record = RevisionRecord(metadata(revision, source.revision_id), (AuditChange("status.event", event.event_id, ChangeOperation.INSERT, None, state),))
    return HistoricalSnapshot(revision, entities), (original, record)


@pytest.mark.parametrize("status, start, end, text", [
    (MealStatus.DELIVERY, date(2026, 10, 23), None, "석식: 10/23~ 배송"),
    (MealStatus.STOPPED, date(2026, 10, 29), None, "석식: 10/29~ 중지"),
    (MealStatus.PAUSED, date(2026, 10, 23), date(2026, 10, 29), "석식: 10/23~10/29 일시중지"),
])
def test_invoice_note_uses_history_not_roster_memo(status, start, end, text):
    source, records = history_source(status, start, end)
    prepared = prepare_monthly_document_data(source, date(2026, 10, 1), date(2026, 10, 31), (Meal.DINNER,), revisions=records)
    assert prepared.batch.deliveries[0].note == text
    assert "명단의 일반 메모" not in prepared.batch.deliveries[0].note
    # Removing a cancelled event from the source must remove its note, too.
    cancelled = HistoricalSnapshot(source.revision_id, {ref: value for ref, value in source.entities.items() if ref.entity_kind != "status.event"})
    assert prepare_monthly_document_data(cancelled, date(2026, 10, 1), date(2026, 10, 31), (Meal.DINNER,), revisions=records).batch.deliveries[0].note == ""


def test_history_destination_is_an_editable_default(tmp_path):
    from src.core.settings import get_settings
    from src.generators.invoice_generator import make_invoice_publication
    from src.templates.config import get_template_data_start_row, get_template_sheet_name, read_template_columns
    source, records = history_source(MealStatus.STOPPED, date(2026, 10, 29), None)
    prepared = prepare_monthly_document_data(source, date(2026, 10, 1), date(2026, 10, 31), (Meal.DINNER,), revisions=records)
    spec = mapping_editor_spec("급식", "invoice", history_column="비고")
    assert "비고" not in spec.locked_targets
    assert "비고" in spec.selectable_source_options
    assert spec.defaults["비고"] == "__auto_history"
    template = get_settings().get_invoice_template_path("급식")
    path = tmp_path / "history.xlsx"
    make_invoice_publication(prepared.batch, {}, str(path), template, history_note_column="비고")
    sheet = get_template_sheet_name(False, "급식")
    columns = read_template_columns(template, sheet_name=sheet)
    book = openpyxl.load_workbook(path)
    try:
        assert book[sheet].cell(get_template_data_start_row(), columns.index("비고") + 1).value == "석식: 10/29~ 중지"
    finally:
        book.close()
    changed = tmp_path / "changed-history.xlsx"
    make_invoice_publication(prepared.batch, {"조식": "__auto_history", "비고": "비고"}, str(changed), template, history_note_column="비고")
    book = openpyxl.load_workbook(changed)
    try:
        assert book[sheet].cell(get_template_data_start_row(), columns.index("조식") + 1).value == "석식: 10/29~ 중지"
        assert book[sheet].cell(get_template_data_start_row(), columns.index("비고") + 1).value == "명단의 일반 메모"
    finally:
        book.close()


def test_invoice_settings_reopen_noop_and_historical_source(tmp_path):
    from src.storage.database_session import DatabaseSession
    from tests.test_delivery_routing import initialize
    source, _ = _snapshot()
    path = tmp_path / "settings.sqlite3"
    selected = InvoiceSettings(False, "비고", "", sunday_week_start=True)
    with DatabaseSession.create(path, "password") as session:
        initialize(session, roster_from_historical_snapshot(source))
        old = session.database.snapshot(source.revision_id)
        record = build_invoice_settings_revision(old, selected, actor=RevisionActor("test", "sid"), recorded_at=datetime.now(UTC), revision_id=uuid4())
        session.append_revision(record)
        current = session.database.snapshot(record.metadata.revision_id)
        assert invoice_settings_from_snapshot(current) == selected
        assert not invoice_settings_from_snapshot(old).sunday_week_start
        assert invoice_settings_from_snapshot(old).include_next_month
        assert build_invoice_settings_revision(current, selected, actor=RevisionActor("test", "sid"), recorded_at=datetime.now(UTC), revision_id=uuid4()) is None
    with DatabaseSession.open(path, "password") as session:
        assert invoice_settings_from_snapshot(session.database.snapshot(record.metadata.revision_id)) == selected


def test_sunday_week_setting_changes_weekly_facts_but_preserves_month_charge():
    from src.domain.invoice_settings import INVOICE_SETTINGS_ID, INVOICE_SETTINGS_KIND
    source, _ = _snapshot()
    revised = HistoricalSnapshot(uuid4(), {**source.entities,
        EntityRef(INVOICE_SETTINGS_KIND, INVOICE_SETTINGS_ID): {"sunday_week_start": True}})
    start, end = date(2026, 10, 1), date(2026, 10, 31)
    old, new = (prepare_monthly_document_data(state, start, end, (Meal.BREAKFAST, Meal.DINNER))
                for state in (source, revised))
    assert new.billing == old.billing and new.entitlements == old.entitlements
    assert old.batch.deliveries[0].weekly[0].end_date == date(2026, 10, 4)
    assert new.batch.deliveries[0].weekly[0].end_date == date(2026, 10, 3)


@pytest.mark.parametrize("state,expected", (
    (None, (False, True)),
    ({"include_next_month": False}, (False, True)),
    ({"sunday_week_start": False}, (False, False)),
    ({"sunday_week_start": True}, (True, True)),
    ({"sunday_week_start": True, "lunchbox_sunday_week_start": False}, (True, False)),
))
def test_week_start_defaults_and_legacy_common_preference(state, expected):
    from src.domain.invoice_settings import INVOICE_SETTINGS_ID, INVOICE_SETTINGS_KIND
    source, _ = _snapshot()
    entities = dict(source.entities)
    if state is not None:
        entities[EntityRef(INVOICE_SETTINGS_KIND, INVOICE_SETTINGS_ID)] = state
    snapshot = HistoricalSnapshot(source.revision_id, entities)
    settings = invoice_settings_from_snapshot(snapshot)
    assert tuple(settings.week_starts_on_sunday(profile) for profile in ("급식", "행복도시락")) == expected
    results = tuple(prepare_monthly_document_data(snapshot, date(2026, 10, 1), date(2026, 10, 31),
        (Meal.BREAKFAST, Meal.DINNER), template_profile=profile) for profile in ("급식", "행복도시락"))
    assert results[0].billing == results[1].billing
    assert results[0].entitlements == results[1].entitlements
    for result, sunday_start in zip(results, expected):
        assert result.calculation_manifest["week_starts_on"] == ("sunday" if sunday_start else "monday")
        assert result.batch.deliveries[0].weekly[0].end_date == date(2026, 10, 3 if sunday_start else 4)


def test_dialog_edits_each_profile_week_independently():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from src.desktop_v2.invoice_settings import InvoiceSettingsDialog
    app = QApplication.instance() or QApplication([])
    dialog = InvoiceSettingsDialog(InvoiceSettings(), columns={"급식": ["평일중식중지=>초1-2,고3"], "행복도시락": ["비고"]})
    try:
        assert dialog.week_starts["급식"].currentData() is False
        assert dialog.week_starts["행복도시락"].currentData() is True
        dialog.week_starts["급식"].setCurrentIndex(1)
        dialog.week_starts["행복도시락"].setCurrentIndex(0)
        assert dialog.selection() == InvoiceSettings(sunday_week_start=True, lunchbox_sunday_week_start=False)
    finally:
        dialog.close()
