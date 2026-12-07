"""Shared path settings beside the executable; personal UI settings stay local."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from PySide6.QtCore import QSettings
from src.storage.file_lock import ExclusiveFileLock

ORGANIZATION = "분당구"
APPLICATION = "급식 배송 운영 SQLite v2"
PATH_KEYS = ("storage/database_path", "storage/backup_directory", "documents/output_directory")
_SAVE_ERROR = ("공통 설정을 저장하지 못했습니다. 설정 파일을 사용하는 창을 닫고 "
               "폴더 연결과 쓰기 권한을 확인한 뒤 다시 시도해주세요.")


def application_directory() -> Path:
    if "__compiled__" in globals():
        # Nuitka onefile extracts modules to a temporary directory.
        return Path(sys.argv[0]).resolve().parent
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def application_lock(base: Path | None = None) -> ExclusiveFileLock:
    directory = (base or application_directory()) / "data"
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise OSError("프로그램 설정 폴더에 접근할 수 없습니다. 연결과 쓰기 권한을 확인해주세요.") from error
    return ExclusiveFileLock(directory / "app.lock")


class DesktopStorageSettings:
    """Explicit QSettings injection preserves test/embedded callers' isolation."""

    def __init__(self, settings: QSettings | None = None, *, base_directory: Path | None = None,
                 app_lock: ExclusiveFileLock | None = None) -> None:
        self.base_directory = Path(base_directory or application_directory()).resolve()
        self.portable = settings is None
        self._settings = settings
        if settings is not None:
            return
        path = self.base_directory / "data" / "settings.ini"
        self._portable_path = path
        # Only this executable folder owns the shared paths. Missing settings
        # start fresh; never read paths from the Windows registry.
        if not path.exists():
            if app_lock is None or not app_lock.acquired or app_lock.path != path.parent / "app.lock":
                raise OSError("공통 설정을 초기화하려면 프로그램 잠금이 필요합니다.")
            path.parent.mkdir(parents=True, exist_ok=True)
            self._portable_values = self._write_portable(path, {"portable/initialized": True}, initialize=True)
        else:
            self._portable_values = self._ini_values(QSettings(str(path), QSettings.Format.IniFormat))

    @staticmethod
    def _ini_values(settings: QSettings) -> dict[str, object]:
        settings.sync()
        values = {key: settings.value(key) for key in settings.allKeys()}
        if settings.status() != QSettings.Status.NoError:
            raise OSError("공통 설정 파일을 읽을 수 없습니다. 연결과 권한을 확인해주세요.")
        return values

    @classmethod
    def _write_portable(
        cls, path: Path, values: dict[str, object], *, initialize: bool = False,
    ) -> dict[str, object]:
        # A failed QSettings sync keeps both its error status and pending
        # changes. Keep all writes off the live file until they can be published.
        error_message = (
            "공통 설정을 초기화하지 못했습니다. 연결과 쓰기 권한을 확인해주세요."
            if initialize else _SAVE_ERROR
        )
        try:
            descriptor, name = tempfile.mkstemp(prefix=".settings-", suffix=".ini", dir=path.parent)
            staged = Path(name)
            temporary = None
            try:
                os.close(descriptor)
                if not initialize:
                    shutil.copyfile(path, staged)
                temporary = QSettings(name, QSettings.Format.IniFormat)
                for key, value in values.items():
                    temporary.setValue(key, value)
                saved = cls._ini_values(temporary)
                temporary = None  # Dispose QSettings before moving/deleting its file.
                if not initialize:
                    os.replace(staged, path)
                elif os.name == "nt":
                    os.rename(staged, path)  # Windows rename refuses an existing target.
                else:
                    os.link(staged, path)  # Publish without replacing another file.
                return saved
            finally:
                temporary = None
                staged.unlink(missing_ok=True)
        except OSError as error:
            raise OSError(error_message) from error

    def _value(self, key: str, default: object) -> object:
        if self._settings is not None:
            return self._settings.value(key, default)
        return self._portable_values.get(key, default)

    def _path(self, key: str) -> Path | None:
        value = self._value(key, "")
        if not isinstance(value, str) or not value.strip():
            return None
        path = Path(value)
        return ((self.base_directory / path) if self.portable and not path.is_absolute() else path).resolve()

    def _stored_path(self, value: str | Path) -> str:
        path = Path(value)
        path = ((self.base_directory / path) if self.portable and not path.is_absolute() else path).resolve()
        if self.portable:
            try:
                return path.relative_to(self.base_directory).as_posix()
            except ValueError:
                pass
        return str(path)

    @property
    def database_path(self) -> Path | None:
        return self._path(PATH_KEYS[0])

    @property
    def backup_directory(self) -> Path | None:
        return self._path(PATH_KEYS[1])

    @property
    def document_output_directory(self) -> Path | None:
        return self._path(PATH_KEYS[2])

    def _save(self, values: dict[str, object]) -> None:
        if self._settings is None:
            self._portable_values = self._write_portable(self._portable_path, values)
            return
        previous = {key: (self._settings.contains(key), self._settings.value(key)) for key in values}
        try:
            for key, value in values.items():
                self._settings.setValue(key, value)
            self._settings.sync()
            if self._settings.status() != QSettings.Status.NoError:
                raise OSError(_SAVE_ERROR)
        except Exception:
            for key, (existed, value) in previous.items():
                if existed:
                    self._settings.setValue(key, value)
                else:
                    self._settings.remove(key)
            self._settings.sync()
            raise

    def save_paths(self, database_path: str | Path, backup_directory: str | Path) -> None:
        self._save({PATH_KEYS[0]: self._stored_path(database_path), PATH_KEYS[1]: self._stored_path(backup_directory)})

    def save_database_path(self, database_path: str | Path) -> None:
        self._save({PATH_KEYS[0]: self._stored_path(database_path)})

    def save_backup_directory(self, directory: str | Path) -> None:
        self._save({PATH_KEYS[1]: self._stored_path(directory)})

    def save_document_output_directory(self, directory: str | Path) -> None:
        self._save({PATH_KEYS[2]: self._stored_path(directory)})


    @property
    def output_retention_months(self) -> int:
        value = self._value("documents/output_retention_months", 1)
        try:
            months = int(value)
        except (TypeError, ValueError):
            return 0
        return months if not isinstance(value, bool) and 0 <= months <= 120 else 0

    def save_output_retention_months(self, months: int) -> None:
        if type(months) is not int or not 0 <= months <= 120:
            raise ValueError("보관기간은 0~120개월로 입력해주세요.")
        self._save({"documents/output_retention_months": months})
