"""Settings hub and computer-local document-folder settings checks."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QDialog, QLabel

from src.desktop_v2.document_output import DefaultDocumentDirectoryDialog
from src.desktop_v2.application import DesktopStartupController
from src.desktop_v2.settings_hub import (
    SettingsAction,
    SettingsHubDialog,
)
from src.storage.database_session import AutomaticBackupResult
from src.storage.database_backup import BackupPasswordRotation


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_settings_hub_has_db_and_computer_local_jobs(app):
    dialog = SettingsHubDialog()
    dialog.show()
    app.processEvents()

    assert tuple(dialog._cards) == tuple(SettingsAction)
    assert [action.label for action in dialog._cards] == [
        "가구 묶기 기준",
        "공통 제공기관",
        "생성 Excel 비밀번호",
        "문서 양식",
        "문서 항목 설정",
        "식수·청구서 설정",
        "식종별 배송 기본값",
        "중지 표시 기간",
        "일시중지 자동변환",
        "배송대타 칼럼 표시",
        "배송순서 입력 방식",
        "초기 명단 적용일",
        "문서 저장 폴더",
        "출력 파일 보관기간",
        "운영 데이터 위치",
        "자동 백업 폴더",
        "운영 파일 비밀번호 변경",
        "구주소 업데이트",
        "주소 API 키",
        "다른 사용자 화면 설정 불러오기",
    ]
    assert not any("조식 배송 규칙" in action.label for action in SettingsAction)
    assert "공통 설정" in SettingsAction.DOCUMENT_DIRECTORY.scope_label
    assert "공통 설정" in SettingsAction.DATABASE_LOCATION.scope_label
    assert "공통 설정" in SettingsAction.BACKUP_DIRECTORY.scope_label
    with pytest.raises(RuntimeError, match="아직 선택"):
        _ = dialog.selected_action
    dialog.close()


def test_scroll_surfaces_keep_their_colors_with_a_dark_system_palette(app):
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QMenu, QScrollArea
    from src.desktop_v2.more_panel import MoreActionsPanel
    from src.desktop_v2.theme import CANVAS, SURFACE

    original = app.palette()
    dark = QPalette(original)
    for role in (QPalette.ColorRole.Window, QPalette.ColorRole.Base):
        dark.setColor(role, QColor("#202020"))
    app.setPalette(dark)
    menu = QMenu()
    menu.addMenu("운영·설정").addAction("설정")
    panel = MoreActionsPanel(menu)
    hub = SettingsHubDialog()
    try:
        panel.resize(320, 300)
        panel.show()
        panel.group_buttons[0].click()
        hub.show()
        for scroll, color in [(panel.findChild(QScrollArea), SURFACE),
                              *((tab, CANVAS) for tab in hub._tab_scrolls)]:
            if scroll in hub._tab_scrolls:
                hub.tabs.setCurrentWidget(scroll)
            app.processEvents()
            image = scroll.viewport().grab().toImage()
            assert image.pixelColor(2, image.height() - 2) == QColor(color)
    finally:
        panel.close()
        hub.close()
        app.setPalette(original)


def test_settings_hub_groups_equal_half_width_cards_at_minimum_size(app):
    dialog = SettingsHubDialog()
    dialog.resize(800, 620)
    dialog.show()
    app.processEvents()

    assert [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())] == ["문서", "배송·식수", "화면", "데이터 관리"]
    assert dialog.tabs.currentIndex() == 0
    actions = [action for group in dialog._group_actions.values() for action in group]
    assert len(actions) == len(set(actions)) == len(SettingsAction)
    assert set(actions) == set(SettingsAction)
    assert SettingsAction.OUTPUT_RETENTION in dialog._group_actions["문서"]
    assert SettingsAction.SUBSTITUTE_COLUMNS in dialog._group_actions["화면"]
    for tab, group in enumerate(dialog._group_actions.values()):
        dialog.tabs.setCurrentIndex(tab)
        app.processEvents()
        widths = {dialog._cards[action].width() for action in group}
        assert max(widths) - min(widths) <= 1
        for action in group:
            card = dialog._cards[action]
            assert card.isVisible()
            assert card.width() < dialog._tab_scrolls[tab].viewport().width() * 0.6
            labels = {label.objectName(): label for label in card.findChildren(QLabel)}
            for name in ("settingsCardTitle", "settingsCardDescription"):
                assert labels[name].height() >= labels[name].minimumSizeHint().height()
    dialog.close()


@pytest.mark.parametrize("action", tuple(SettingsAction))
def test_settings_card_click_accepts_the_exact_job(app, action):
    dialog = SettingsHubDialog()

    dialog._cards[action].click()
    app.processEvents()

    assert dialog.result() == QDialog.DialogCode.Accepted
    assert dialog.selected_action is action


def test_directory_settings_dialog_requires_an_existing_folder(
    app,
    tmp_path: Path,
):
    chosen = tmp_path / "센터 문서"
    chosen.mkdir()
    picker_calls: list[tuple[str, str]] = []

    def picker(_parent, title, start):
        picker_calls.append((title, start))
        return str(chosen)

    dialog = DefaultDocumentDirectoryDialog(None, directory_picker=picker)
    assert not dialog._save_button.isEnabled()

    dialog.findChild(type(dialog._save_button), "quietAction").click()
    app.processEvents()

    assert picker_calls == [("기본 문서 폴더 선택", "")]
    assert dialog.selected_directory == chosen.resolve()
    assert dialog._save_button.isEnabled()
    assert chosen.name in dialog._name.text()
    dialog.close()


def test_settings_folder_job_saves_path_without_running_password_controller(
    tmp_path: Path,
):
    chosen = tmp_path / "문서함"
    chosen.mkdir()
    window = object()

    class Settings:
        document_output_directory = None

        def __init__(self):
            self.saved: Path | None = None

        def save_document_output_directory(self, directory):
            self.saved = Path(directory)

    settings = Settings()

    class Hub:
        selected_action = SettingsAction.DOCUMENT_DIRECTORY

        def __init__(self, parent=None):
            assert parent is window

        @staticmethod
        def exec():
            return QDialog.DialogCode.Accepted

    class Directory:
        selected_directory = chosen

        def __init__(self, current, parent=None):
            assert current is None
            assert parent is window

        @staticmethod
        def exec():
            return QDialog.DialogCode.Accepted

    controller = DesktopStartupController(
        settings=settings,
        settings_hub_dialog_type=Hub,
        document_directory_dialog_type=Directory,
        export_password_controller_type=lambda *_args: pytest.fail(
            "비밀번호 controller를 실행하면 안 됩니다"
        ),
    )

    controller._run_settings_hub(SimpleNamespace(), window)

    assert settings.saved == chosen


@pytest.mark.parametrize("accepted", [False, True])
def test_user_view_layout_action_runs_import_instead_of_directory_settings(accepted):
    imports = []
    window = SimpleNamespace(
        _user_view_layout_controller=SimpleNamespace(run=lambda: imports.append(True)),
    )

    class Hub:
        selected_action = SettingsAction.USER_VIEW_LAYOUT

        def __init__(self, parent=None):
            assert parent is window

        def exec(self):
            return QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected

    controller = DesktopStartupController(
        settings=SimpleNamespace(document_output_directory=None),
        settings_hub_dialog_type=Hub,
        document_directory_dialog_type=lambda *_args, **_kwargs: pytest.fail(
            "화면 설정 불러오기에서 문서 저장 폴더 설정을 열면 안 됩니다"
        ),
    )

    controller._run_settings_hub(SimpleNamespace(), window)

    assert imports == ([True] if accepted else [])


@pytest.mark.parametrize("accepted", [False, True])
def test_location_job_closes_window_only_after_success(accepted):
    session = object()
    settings = object()
    closed = []

    class Window:
        def close(self):
            closed.append(True)

    window = Window()

    class Hub:
        selected_action = SettingsAction.DATABASE_LOCATION

        def __init__(self, parent=None):
            assert parent is window

        def exec(self):
            return QDialog.DialogCode.Accepted

    class Location:
        def __init__(self, current_session, current_settings, parent=None):
            assert current_session is session
            assert current_settings is settings
            assert parent is window

        def exec(self):
            return QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected

    controller = DesktopStartupController(
        settings=settings,
        settings_hub_dialog_type=Hub,
        database_location_dialog_type=Location,
    )
    controller._run_settings_hub(session, window)
    assert closed == ([True] if accepted else [])


@pytest.mark.parametrize("accepted", [False, True])
def test_backup_folder_job_keeps_window_open(accepted):
    session = object()
    settings = object()
    calls = []

    class Window:
        def close(self):
            calls.append("closed")

    window = Window()

    class Hub:
        selected_action = SettingsAction.BACKUP_DIRECTORY

        def __init__(self, parent=None):
            assert parent is window

        def exec(self):
            return QDialog.DialogCode.Accepted

    class BackupFolder:
        def __init__(self, current_session, current_settings, parent=None):
            assert current_session is session
            assert current_settings is settings
            assert parent is window

        def exec(self):
            calls.append("opened")
            return QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected

    controller = DesktopStartupController(
        settings=settings,
        settings_hub_dialog_type=Hub,
        backup_directory_dialog_type=BackupFolder,
    )
    controller._run_settings_hub(session, window)
    assert calls == ["opened"]


@pytest.mark.parametrize("accepted,changed,backup_error", [
    (False, False, None), (True, False, None),
    (True, True, None), (True, True, OSError("backup unavailable")),
])
def test_operating_password_route_reports_result_without_closing_window(accepted, changed, backup_error):
    session = object()
    calls = []

    class Window:
        def close(self):
            calls.append("closed")

    window = Window()

    class Hub:
        selected_action = SettingsAction.DATABASE_PASSWORD

        def __init__(self, parent=None):
            assert parent is window

        def exec(self):
            return QDialog.DialogCode.Accepted

    class Password:
        password_changed = changed
        backup_result = AutomaticBackupResult(error=backup_error)

        def __init__(self, current_session, parent=None):
            assert current_session is session
            assert parent is window

        def exec(self):
            return QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected

    class Messages:
        @staticmethod
        def information(_parent, title, body):
            calls.append(("information", title, body))

        @staticmethod
        def warning(_parent, title, body):
            calls.append(("warning", title, body))

    controller = DesktopStartupController(
        settings=SimpleNamespace(),
        settings_hub_dialog_type=Hub,
        database_password_dialog_type=Password,
        database_location_dialog_type=lambda *_args, **_kwargs: pytest.fail("location route opened"),
        export_password_controller_type=lambda *_args: pytest.fail("Excel password route opened"),
        message_box=Messages,
    )
    controller._run_settings_hub(session, window)
    if not accepted:
        assert calls == []
    elif not changed:
        assert len(calls) == 1 and calls[0][0] == "information"
        assert "변경 없음" in calls[0][1]
    elif backup_error:
        assert len(calls) == 1 and calls[0][0] == "warning"
        assert "운영 파일 비밀번호는 새 비밀번호로 변경됐습니다" in calls[0][2]
        assert "백업을 열던 비밀번호는 파일마다 다를 수 있습니다" in calls[0][2]
    else:
        assert len(calls) == 1 and calls[0][0] == "information"
        assert "변경됐습니다" in calls[0][2]
        assert "자동 백업 폴더가 설정되지 않아" in calls[0][2]


def test_operating_password_route_reports_partial_rotation(app, tmp_path):
    session = object()
    window = object()
    calls = []
    class Hub:
        selected_action = SettingsAction.DATABASE_PASSWORD
        def __init__(self, parent=None):
            assert parent is window
        def exec(self):
            return QDialog.DialogCode.Accepted
    class Password:
        password_changed = True
        backup_result = AutomaticBackupResult(rotation=BackupPasswordRotation(
            updated=(tmp_path / "updated.mealbackup",),
            failed=((tmp_path / "failed.mealbackup", "locked"),),
            unreadable=(tmp_path / "corrupt.mealbackup",),
        ))
        def __init__(self, current_session, parent=None):
            assert current_session is session and parent is window
        def exec(self):
            return QDialog.DialogCode.Accepted
    class Messages:
        @staticmethod
        def warning(_parent, title, body):
            calls.append((title, body))
    controller = DesktopStartupController(
        settings=SimpleNamespace(),
        settings_hub_dialog_type=Hub,
        database_password_dialog_type=Password,
        message_box=Messages,
    )
    controller._run_settings_hub(session, window)
    assert len(calls) == 1
    assert "변경 완료" in calls[0][0]
    assert "갱신: 1개, 실패: 1개, 확인 불가: 1개" in calls[0][1]
    assert "백업을 열던 비밀번호는 파일마다 다를 수 있습니다" in calls[0][1]


@pytest.mark.parametrize("completed", [False, True])
def test_output_mapping_setting_routes_without_reimport_and_refreshes_on_save(completed):
    session = object()
    window = object()
    roster = object()
    calls = []

    class Hub:
        selected_action = SettingsAction.DOCUMENT_COLUMN_MAPPING

        def __init__(self, parent=None):
            assert parent is window

        def exec(self):
            return QDialog.DialogCode.Accepted

    class MappingController:
        def __init__(self, current_session):
            assert current_session is session

        def run(self, parent):
            assert parent is window
            calls.append("mapping")
            return SimpleNamespace(completed=completed, roster=roster if completed else None)

    controller = DesktopStartupController(
        settings=SimpleNamespace(),
        settings_hub_dialog_type=Hub,
        document_column_mapping_controller_type=MappingController,
    )
    controller._replace_roster_if_changed = lambda s, w, r: calls.append((s, w, r))
    controller._run_settings_hub(session, window)
    assert calls == (["mapping", (session, window, roster)] if completed else ["mapping"])


def test_sequence_mode_setting_routes_and_refreshes_after_save():
    session = object()
    window = object()
    roster = object()
    calls = []

    class Hub:
        selected_action = SettingsAction.SEQUENCE_MODE

        def __init__(self, parent=None):
            assert parent is window

        def exec(self):
            return QDialog.DialogCode.Accepted

    class ModeController:
        def __init__(self, current_session):
            assert current_session is session

        def run(self, parent):
            assert parent is window
            calls.append("mode")
            return SimpleNamespace(completed=True, roster=roster)

    controller = DesktopStartupController(
        settings=SimpleNamespace(),
        settings_hub_dialog_type=Hub,
        sequence_mode_controller_type=ModeController,
    )
    controller._replace_roster_if_changed = lambda s, w, r: calls.append((s, w, r))
    controller._run_settings_hub(session, window)
    assert calls == ["mode", (session, window, roster)]
