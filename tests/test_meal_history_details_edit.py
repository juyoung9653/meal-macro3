"""Corrections stay per-action, revision-backed and independent of delivery facts."""
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QSettings
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton, QTableView
from shiboken6 import isValid

from src.desktop_v2.application import DesktopStartupController
from src.desktop_v2.meal_history import build_meal_history_entries_by_person
from src.desktop_v2.meal_history_details import MealHistoryDetailsController, MealHistoryDetailsDialog
from src.desktop_v2.monthly_meal_history import MonthlyMealHistoryDialog
from src.desktop_v2.person_history import PersonHistoryDialog, create_person_history_dialog
from src.desktop_v2.roster_window import RosterWindow
from src.desktop_v2.workspace_tools import MonthlyOverviewDialog
from src.domain.meal_history_details import build_meal_history_details_revision
from src.domain.status import MealStatus
from src.domain.roster import Meal
from src.services.monthly_meal_history import build_monthly_meal_history
from src.services.revision_restore import restore_revision
from tests.test_meal_history_cancellation import (
    ACTOR, DAY, STAMP, Messages, initialize, load_revision_chain, rows, session, status, cancel,
)


def prepare(session, target, channel="전화", note="수정 비고"):
    current = session.database.current_roster()
    return build_meal_history_details_revision(
        session.database.snapshot(current.revision_id), load_revision_chain(session.database, current.revision_id),
        target, channel, note, actor=ACTOR, recorded_at=STAMP + timedelta(hours=1), revision_id=uuid4())


def test_details_persist_without_changing_status_and_restore(session):
    pid = initialize(session)
    target = status(session, pid, MealStatus.STOPPED)
    original = session.database.current_roster().revision_id
    original_record = session.database.revision(target.revision_id)
    record = prepare(session, target)
    session.append_revision(record)
    assert session.database.status_history(pid, Meal.DINNER).status_on(DAY) is MealStatus.STOPPED
    assert session.database.revision(target.revision_id) == original_record
    assert rows(session, pid)[-1][2:5:2] == ("전화", "수정 비고")
    current = session.database.current_roster()
    monthly = build_monthly_meal_history(session.database.snapshot(current.revision_id),
        load_revision_chain(session.database, current.revision_id), DAY.year, DAY.month)
    assert [(r.intake_channel, r.note, r.target) for r in monthly.entries] == [("전화", "수정 비고", target)]
    assert prepare(session, target) is None
    session.append_revision(prepare(session, target, "", ""))
    assert rows(session, pid)[-1][2:5:2] == ("-", "")
    restore_revision(session, record.metadata.revision_id, session.database.current_roster().revision_id, ACTOR)
    assert rows(session, pid)[-1][2:5:2] == ("전화", "수정 비고")
    restore_revision(session, original, session.database.current_roster().revision_id, ACTOR)
    assert rows(session, pid)[-1][2:5:2] == ("-", "")
    session.append_revision(prepare(session, target, "메일", "복구 후 수정"))
    session.database.check_integrity()
    assert rows(session, pid)[-1][2:5:2] == ("메일", "복구 후 수정")


def test_edit_one_action_does_not_touch_other_actions_and_cancel_still_works(session):
    pid = initialize(session, row_add=True)
    target = build_meal_history_entries_by_person(load_revision_chain(session.database,
        session.database.current_roster().revision_id))[pid][0].target
    stopped = status(session, pid, MealStatus.STOPPED)
    session.append_revision(prepare(session, stopped))
    assert rows(session, pid)[0][2:5:2] == ("-", "")
    assert rows(session, pid)[1][2:5:2] == ("전화", "수정 비고")
    cancel(session, stopped)
    with pytest.raises(ValueError):
        prepare(session, stopped)
    session.append_revision(prepare(session, target, "메일", "가입 확인"))
    assert rows(session, pid)[0][2:5:2] == ("메일", "가입 확인")


def test_controller_and_person_view_refresh(session):
    app = QApplication.instance() or QApplication([])
    pid = initialize(session)
    target = status(session, pid, MealStatus.STOPPED)
    view = create_person_history_dialog(session, session.database.current_roster().person(pid), Meal.DINNER)
    requested = []
    view.meal_history_details_requested.connect(requested.append)
    table = view.findChild(QTableView, "history_식종 변경")
    view._edit_meal_details(table.model().index(0, 2))
    assert requested == [target]
    class EditDialog(MealHistoryDetailsDialog):
        def exec(self):
            self.channel.setCurrentText("기타")
            self.note.setPlainText("확인 완료")
            return QDialog.DialogCode.Accepted
    controller = MealHistoryDetailsController(session, dialog_type=EditDialog, message_box=Messages())
    assert controller.run(target, view.expected_revision_id, view) is not None
    view.reload_meal_history(session)
    assert table.model().rows[0][2:5:2] == ("기타", "확인 완료")
    view.close()


def test_cancel_editor_does_not_write_and_stale_revision_is_rejected(session):
    app = QApplication.instance() or QApplication([])
    pid = initialize(session)
    target = status(session, pid, MealStatus.STOPPED)
    expected = session.database.current_roster().revision_id
    class CancelDialog(MealHistoryDetailsDialog):
        def exec(self):
            return QDialog.DialogCode.Rejected
    controller = MealHistoryDetailsController(session, dialog_type=CancelDialog, message_box=Messages())
    assert controller.run(target, expected) is None
    assert session.database.current_roster().revision_id == expected
    session.append_revision(prepare(session, target))
    assert controller.run(target, expected) is None


@pytest.fixture
def history_window(session, tmp_path):
    app = QApplication.instance() or QApplication([])
    person_id = initialize(session)
    target = status(session, person_id, MealStatus.STOPPED)
    settings = QSettings(str(tmp_path / "history-screen.ini"), QSettings.Format.IniFormat)

    def make_window(*args, **kwargs):
        return RosterWindow(*args, column_settings=settings, inactive_settings=settings, **kwargs)

    controller = DesktopStartupController(settings=SimpleNamespace(), roster_window_type=make_window)
    access = SimpleNamespace(exec=lambda: QDialog.DialogCode.Accepted, session=session)
    outcome = controller._start_with_dialog(access, None)
    try:
        window = outcome.window
        window.show()
        window._set_day(DAY)
        window.restore_person_cell((person_id, "name"))
        app.processEvents()
        yield window, person_id, target
    finally:
        outcome.close()
        app.processEvents()


def _visible_dialog(window, dialog_type):
    return next(dialog for dialog in window.findChildren(dialog_type) if dialog.isVisible())


def _open_source(window, source):
    if source == "personal":
        window._meal_history_all_button.click()
        return _visible_dialog(window, PersonHistoryDialog)
    if source == "monthly":
        window._monthly_overview_action.trigger()
        overview = _visible_dialog(window, MonthlyOverviewDialog)
        overview.tabs.setCurrentWidget(overview.history)
        return overview
    window._monthly_meal_history_action.trigger()
    return _visible_dialog(window, MonthlyMealHistoryDialog)


def _request_details(source):
    if isinstance(source, PersonHistoryDialog):
        table = source.findChild(QTableView, "history_식종 변경")
        table.doubleClicked.emit(table.model().index(0, 4))
    else:
        history = source.history if isinstance(source, MonthlyOverviewDialog) else source
        history.table.cellDoubleClicked.emit(0, 5)


def _click_button(dialog, text):
    next(button for button in dialog.findChildren(QPushButton)
         if button.text() == text and button.isVisible()).click()
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("source", ["personal", "monthly", "standalone_monthly"])
def test_closing_history_discards_open_details_and_its_workflow(session, history_window, source):
    window, _, _ = history_window
    before = session.database.current_roster().revision_id
    for _ in range(2):
        history = _open_source(window, source)
        _request_details(history)
        edit = _visible_dialog(window, MealHistoryDetailsDialog)
        edit.note.setPlainText("저장 전 입력")
        _click_button(history, "닫기")
        assert not isValid(edit)
        assert not window._dialog_workflows
        assert session.database.current_roster().revision_id == before


@pytest.mark.parametrize("source", ["personal", "monthly", "standalone_monthly"])
def test_reopening_details_from_same_history_loads_latest_record(session, history_window, monkeypatch, source):
    window, person_id, target = history_window
    warnings, errors = [], []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args))
    history = _open_source(window, source)
    _request_details(history)
    stale_edit = _visible_dialog(window, MealHistoryDetailsDialog)
    stale_edit.note.setPlainText("먼저 열어 둔 입력")

    latest = prepare(session, target, "전화", "다른 창에서 저장한 비고")
    session.append_revision(latest)
    _click_button(stale_edit, "저장")
    assert stale_edit.isVisible()
    assert stale_edit.note.toPlainText() == "먼저 열어 둔 입력"
    assert len(warnings) == 1
    assert session.database.current_roster().revision_id == latest.metadata.revision_id
    _click_button(stale_edit, "취소")

    _request_details(history)
    edit = _visible_dialog(window, MealHistoryDetailsDialog)
    assert edit.channel.currentData() == "전화"
    assert edit.note.toPlainText() == "다른 창에서 저장한 비고"
    edit.note.setPlainText("최신 값을 확인한 뒤 저장")
    _click_button(edit, "저장")
    assert not errors and len(warnings) == 1
    assert rows(session, person_id)[0][2:5:2] == ("전화", "최신 값을 확인한 뒤 저장")
    assert session.database.latest_revision().metadata.decisions["meal_history_details"] == target.state()


def test_reopening_details_for_cancelled_record_prompts_refresh(session, history_window, monkeypatch):
    window, person_id, _ = history_window
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args))
    other = status(session, person_id, MealStatus.PAUSED, DAY + timedelta(days=2), DAY + timedelta(days=3))
    history = _open_source(window, "personal")
    _, cancelled = cancel(session, other)

    _request_details(history)
    assert not any(dialog.isVisible() for dialog in window.findChildren(MealHistoryDetailsDialog))
    assert len(errors) == 1 and "조회 창을 새로고침하거나 다시 열어주세요" in errors[0][2]
    assert session.database.current_roster().revision_id == cancelled.metadata.revision_id
    assert rows(session, person_id)[0][1] == "중지"
