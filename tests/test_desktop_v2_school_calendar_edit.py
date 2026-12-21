from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QDate
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from src.desktop_v2.school_calendar_edit import (
    SchoolCalendarEditController,
    SchoolCalendarEditDialog,
    SchoolCalendarEditStatus,
)
from src.domain.revisions import (
    AuditChange,
    ChangeOperation,
    RevisionActor,
    RevisionMetadata,
    RevisionRecord,
    RevisionSource,
)
from src.domain.roster import (
    InclusiveDateRange,
    Meal,
    MealEnrollment,
    Person,
    PersonProfile,
    RosterSnapshot,
)
from src.domain.entitlements import (
    LunchDayRule,
    SchoolLunchMark,
)
from src.domain.school_calendar import (
    SCHOOL_LUNCH_SCHEDULE_KIND,
    SchoolLunchCalendar,
    SchoolLunchDay,
    SchoolLunchSchoolSchedule,
    school_lunch_calendar_from_snapshot,
    school_lunch_school_schedule_state,
)
from src.domain.school_calendar_edits import apply_school_lunch_rule_period
from src.domain.projections import roster_audit_changes
from src.importing.school_calendar import SchoolVacationRow
from src.services.school_calendar_history import SchoolCalendarImportEntry
from src.storage.database_session import DatabaseSession


BASE_REVISION_ID = UUID("93000000-0000-0000-0000-000000000001")
PERSON_ID = UUID("93000000-0000-0000-0000-000000000002")
CALENDAR_REVISION_ID = UUID("93000000-0000-0000-0000-000000000003")
EDIT_REVISION_ID = UUID("93000000-0000-0000-0000-000000000004")


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _schedule() -> SchoolLunchSchoolSchedule:
    coverage = InclusiveDateRange(date(2026, 8, 17), date(2026, 8, 28))
    days = []
    current = coverage.starts_on
    while current <= coverage.ends_on:
        if current.weekday() < 5:
            mark = (
                SchoolLunchMark.VENDOR_REQUIRED
                if date(2026, 8, 19) <= current <= date(2026, 8, 25)
                else SchoolLunchMark.SCHOOL_PROVIDES
            )
            days.append(SchoolLunchDay(current, LunchDayRule(mark)))
        current = date.fromordinal(current.toordinal() + 1)
    return SchoolLunchSchoolSchedule("분당초", (coverage,), tuple(days))


def _base_revision() -> RevisionRecord:
    roster = RosterSnapshot(
        BASE_REVISION_ID,
        (Person(PERSON_ID, PersonProfile("아동", school_name="분당초", grade="6")),),
        enrollments=(MealEnrollment(PERSON_ID, Meal.LUNCH),),
    )
    return RevisionRecord(
        RevisionMetadata(
            BASE_REVISION_ID,
            None,
            datetime(2026, 8, 31, 0, 0, tzinfo=UTC),
            date(2026, 8, 1),
            RevisionActor("tester", "S-1-5-21-test"),
            "학교 일정 편집 기준 명단",
            RevisionSource.UI,
        ),
        roster_audit_changes(None, roster),
    )


def _calendar_revision(schedule: SchoolLunchSchoolSchedule) -> RevisionRecord:
    return RevisionRecord(
        RevisionMetadata(
            CALENDAR_REVISION_ID,
            BASE_REVISION_ID,
            datetime(2026, 8, 31, 1, 0, tzinfo=UTC),
            date(2026, 8, 17),
            RevisionActor("tester", "S-1-5-21-test"),
            "학교 일정 최초 저장",
            RevisionSource.UI,
        ),
        (
            AuditChange(
                SCHOOL_LUNCH_SCHEDULE_KIND,
                schedule.entity_id,
                ChangeOperation.INSERT,
                before=None,
                after=school_lunch_school_schedule_state(schedule),
            ),
        ),
    )


def test_dialog_reopens_stored_segments_and_marks_only_actual_changes(
    qapp: QApplication,
):
    dialog = SchoolCalendarEditDialog(SchoolLunchCalendar((_schedule(),)))
    try:
        qapp.processEvents()
        assert dialog._ledger.rowCount() == 1
        assert not dialog._save.isEnabled()
        assert "분당초" in dialog._school_title.text()

        dialog._ledger.selectRow(0)
        qapp.processEvents()
        dialog._starts_on.setDate(QDate(2026, 8, 20))
        dialog._ends_on.setDate(QDate(2026, 8, 26))
        dialog._apply.click()
        qapp.processEvents()

        assert dialog.changed_school_count() == 1
        assert dialog.changed_weekday_count() == 2
        assert dialog._save.isEnabled()
        assert any(
            dialog._ledger.item(row, 4).text() == "수정됨"
            for row in range(dialog._ledger.rowCount())
        )
        dialog._save.click()
        assert dialog.result() == QDialog.DialogCode.Accepted
        updated = dialog.edited_schedules()[0]
        assert updated.rule_on(date(2026, 8, 19)).mark is SchoolLunchMark.SCHOOL_PROVIDES
        assert updated.rule_on(date(2026, 8, 26)).mark is SchoolLunchMark.VENDOR_REQUIRED
    finally:
        dialog.close()


def test_weekend_only_edit_keeps_existing_period(qapp):
    original = _schedule()
    dialog = SchoolCalendarEditDialog(SchoolLunchCalendar((original,)))
    try:
        dialog._starts_on.setDate(QDate(2026, 8, 22))
        dialog._ends_on.setDate(QDate(2026, 8, 23))
        dialog._apply.click()
        assert "평일을 하루 이상" in dialog._error.text()
        assert dialog._current_schedule() == original
        assert not dialog._save.isEnabled()
    finally:
        dialog.close()


def test_extend_up_to_neighbouring_vacation_and_reset_pending_dates(qapp):
    schedule = _schedule()
    first = InclusiveDateRange(date(2026, 8, 17), date(2026, 8, 18))
    second = InclusiveDateRange(date(2026, 8, 25), date(2026, 8, 28))
    mark = SchoolLunchMark.VENDOR_REQUIRED
    schedule = replace(schedule, days=tuple(
        SchoolLunchDay(item.service_on, LunchDayRule(
            mark if first.contains(item.service_on) or second.contains(item.service_on)
            else SchoolLunchMark.SCHOOL_PROVIDES
        )) for item in schedule.days
    ))
    entries = tuple(
        SchoolCalendarImportEntry(uuid4(), str(index), datetime(2026, 8, 1, tzinfo=UTC),
            f"{index}.xlsx", (SchoolVacationRow(3, schedule.school_name, period.starts_on,
                                              mark, period.ends_on, mark),))
        for index, period in enumerate((first, second))
    )
    dialog = SchoolCalendarEditDialog(SchoolLunchCalendar((schedule,)))
    try:
        dialog.set_import_history(entries)
        assert dialog._ends_on.maximumDate() == QDate(2026, 8, 24)
        dialog._ends_on.setDate(QDate(2026, 8, 24))
        dialog._apply.click()
        assert dialog._ledger.item(0, 1).text() == "2026.08.24"
        assert dialog.vacation_scope_overrides()[0].calendar_revision_id == entries[0].revision_id
        dialog._period_choice.setCurrentIndex(1)
        assert dialog._starts_on.minimumDate() == QDate(2026, 8, 25)
        assert dialog._ledger.item(0, 0).text() == "2026.08.25"
        assert dialog._ledger.item(0, 4).text() == "저장값"
        dialog._period_choice.setCurrentIndex(2)
        assert dialog._ledger.rowCount() == 2
        dialog._reset_school.click()
        assert dialog._ledger.item(0, 1).text() == "2026.08.18"
        assert not dialog.vacation_scope_overrides()
        assert not dialog._save.isEnabled()
    finally:
        dialog.close()


def test_empty_center_period_stays_hidden_and_can_be_added(qapp):
    original = _schedule()
    empty = replace(original, days=tuple(replace(item, rule=LunchDayRule(SchoolLunchMark.SCHOOL_PROVIDES)) for item in original.days))
    dialog = SchoolCalendarEditDialog(SchoolLunchCalendar((empty,)))
    assert dialog._ledger.rowCount() == 0
    dialog._new_period.click()
    dialog._starts_on.setDate(QDate(2026, 8, 20))
    dialog._ends_on.setDate(QDate(2026, 8, 21))
    dialog._apply.click()
    assert dialog._ledger.rowCount() == 1
    assert dialog._ledger.item(0, 0).text() == "2026.08.20"
    assert dialog._ledger.item(0, 1).text() == "2026.08.21"
    assert dialog._current_schedule().rule_on(date(2026, 8, 19)).mark is SchoolLunchMark.SCHOOL_PROVIDES
    dialog.close()


def test_shortening_confirms_only_removed_grade_dates_and_saves_both_schools(qapp, tmp_path):
    original = _schedule()
    for day, grade in [(19, "6학년"), (21, "2학년"), (25, "4학년")]:
        when = date(2026, 8, day)
        original = apply_school_lunch_rule_period(
            original, InclusiveDateRange(when, when),
            LunchDayRule(SchoolLunchMark.SCHOOL_PROVIDES, frozenset({grade})),
        )
    other = replace(_schedule(), school_name="다른초")
    record = _calendar_revision(original)
    record = replace(record, changes=record.changes + _calendar_revision(other).changes)

    class Messages(QMessageBox):
        questions = []

        def exec(self):
            self.questions.append((self.text(), self.defaultButton().text()))
            return self.StandardButton.No if len(self.questions) == 1 else self.StandardButton.Yes

        @staticmethod
        def critical(*args):
            raise AssertionError(args)

    class EditBoth(SchoolCalendarEditDialog):
        def __init__(self, calendar, parent=None):
            super().__init__(calendar, parent, message_box=Messages)

        def exec(self):
            self._school_search.setText("분당초")
            self._starts_on.setDate(QDate(2026, 8, 20))
            self._ends_on.setDate(QDate(2026, 8, 24))
            self._apply.click()
            text, default = Messages.questions[0]
            assert default == "아니요"
            assert "분당초" in text and "모든 학년" in text
            assert "2026.08.19 · 6학년" in text and "2026.08.25 · 4학년" in text
            assert "2학년" not in text
            assert self._current_schedule() == original
            assert not self._save.isEnabled()
            self._apply.click()
            assert self._ledger.item(0, 4).text() == "수정됨"
            assert self.changed_weekday_count() == 2

            self._school_search.setText("다른초")
            self._ends_on.setDate(QDate(2026, 8, 24))
            self._apply.click()
            assert len(Messages.questions) == 2
            assert self._ledger.item(0, 4).text() == "수정됨"
            assert self.changed_school_count() == 2
            self._save.click()
            return self.result()

    path = tmp_path / "schedule.sqlite3"
    with DatabaseSession.create(path, "password", "recovery") as session:
        session.append_revision(_base_revision())
        session.append_revision(record)
        outcome = SchoolCalendarEditController(
            session, dialog_type=EditBoth, message_box=Messages,
            actor_provider=lambda: RevisionActor("tester", "test"),
        ).run()
        assert outcome.completed

    with DatabaseSession.open(path, "password") as session:
        snapshot = session.database.snapshot(session.database.latest_revision_id())
        calendar = school_lunch_calendar_from_snapshot(snapshot)
        dialog = SchoolCalendarEditDialog(calendar)
        try:
            dialog._school_search.setText("분당초")
            assert dialog._ledger.item(0, 0).text() == "2026.08.20"
            assert dialog._ledger.item(0, 1).text() == "2026.08.24"
            assert dialog._ledger.item(0, 4).text() == "저장값"
            for day in (19, 25):
                assert dialog._current_schedule().rule_on(date(2026, 8, day)) == LunchDayRule(
                    SchoolLunchMark.SCHOOL_PROVIDES
                )
            inside = date(2026, 8, 21)
            assert dialog._current_schedule().rule_on(inside) == original.rule_on(inside)
            dialog._school_search.setText("다른초")
            assert dialog._ledger.item(0, 1).text() == "2026.08.24"
        finally:
            dialog.close()


def test_controller_commits_one_ui_revision_and_backup_restores_it(
    qapp: QApplication,
    tmp_path: Path,
):
    del qapp
    original = _schedule()
    edited = apply_school_lunch_rule_period(
        original,
        InclusiveDateRange(date(2026, 8, 17), date(2026, 8, 18)),
        LunchDayRule(SchoolLunchMark.VENDOR_REQUIRED),
    )

    class AcceptedDialog:
        import_requested = False

        def __init__(self, calendar, parent=None):
            del parent
            assert calendar.schedule_for("분당초") == original

        @staticmethod
        def exec():
            return QDialog.DialogCode.Accepted

        @staticmethod
        def edited_schedules():
            return (edited,)

    class Messages:
        @staticmethod
        def critical(*args):
            raise AssertionError(args)

        @staticmethod
        def warning(*args):
            raise AssertionError(args)

    backup_directory = tmp_path / "backups"
    backup_directory.mkdir()
    database_path = tmp_path / "operations.sqlite3"
    with DatabaseSession.create(
        database_path,
        "user-password",
        "recovery-password",
        backup_directory=backup_directory,
    ) as session:
        session.append_revision(_base_revision())
        session.append_revision(_calendar_revision(original))
        outcome = SchoolCalendarEditController(
            session,
            dialog_type=AcceptedDialog,
            actor_provider=lambda: RevisionActor("tester", "S-1-5-21-test"),
            recorded_at_provider=lambda: datetime(2026, 8, 31, 2, 0, tzinfo=UTC),
            revision_id_factory=lambda: EDIT_REVISION_ID,
            message_box=Messages,
        ).run()

        assert outcome.completed
        assert outcome.roster is not None
        assert outcome.roster.revision_id == EDIT_REVISION_ID
        assert outcome.backup_result is not None
        assert outcome.backup_result.record is not None
        backup_path = outcome.backup_result.record.path
        latest = session.database.latest_revision()
        assert latest is not None
        assert latest.metadata.source is RevisionSource.UI
        assert latest.import_batch is None

    restored_path = tmp_path / "restored.sqlite3"
    with DatabaseSession.restore_and_open_with_user_password(
        backup_path,
        restored_path,
        "user-password",
    ) as restored:
        stored = school_lunch_calendar_from_snapshot(
            restored.database.snapshot(EDIT_REVISION_ID)
        )
        assert stored.schedule_for("분당초") == edited
        restored.database.check_integrity()


def test_controller_routes_to_excel_import_when_no_calendar_is_stored(
    qapp: QApplication,
    tmp_path: Path,
):
    del qapp
    with DatabaseSession.create(
        tmp_path / "empty-calendar.sqlite3",
        "user-password",
        "recovery-password",
    ) as session:
        session.append_revision(_base_revision())
        outcome = SchoolCalendarEditController(session).run()

    assert outcome.status is SchoolCalendarEditStatus.IMPORT_REQUESTED
