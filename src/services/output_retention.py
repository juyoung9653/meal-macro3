"""Remove expired output files while preserving operating databases and backups."""
from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime
import logging
from pathlib import Path
import stat


_STORAGE_EXTENSIONS = {".db", ".sqlite", ".sqlite3", ".mealbackup", ".mealreplica"}
_CREDENTIAL_SUFFIX = ".credentials.json"
_DATABASE_COMPANION_SUFFIXES = (".lock", "-journal", "-shm", "-wal")


@dataclass(frozen=True)
class CleanupResult:
    deleted: tuple[Path, ...] = ()
    failed: tuple[Path, ...] = ()


def retention_cutoff(now: datetime, months: int) -> datetime:
    year, month = divmod(now.year * 12 + now.month - 1 - months, 12)
    month += 1
    return now.replace(year=year, month=month, day=min(now.day, monthrange(year, month)[1]))


def _linked(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _is_storage_file(path: Path, database_path: Path | None) -> bool:
    name = path.name
    lower_name = name.casefold()
    if lower_name.endswith(_CREDENTIAL_SUFFIX):
        return True

    candidates = [path]
    for suffix in _DATABASE_COMPANION_SUFFIXES:
        if len(name) > len(suffix) and lower_name.endswith(suffix):
            candidates.append(path.with_name(name[:-len(suffix)]))
            break
    # Existing operating files can use any extension. Their adjacent password
    # information file identifies them even if a different DB is configured.
    return any(
        candidate == database_path
        or candidate.suffix.casefold() in _STORAGE_EXTENSIONS
        or candidate.with_name(candidate.name + _CREDENTIAL_SUFFIX).exists()
        for candidate in candidates
    )


def cleanup_output_files(
    base_directory: Path,
    months: int,
    *,
    now: datetime | None = None,
    database_path: Path | None = None,
) -> CleanupResult:
    if type(months) is not int or not 0 <= months <= 120:
        raise ValueError("보관기간은 0~120개월이어야 합니다.")
    if months == 0:
        return CleanupResult()
    base = Path(base_directory).resolve()
    root = base / "output"
    if not root.exists():
        return CleanupResult()
    if _linked(root) or root.resolve() != root or not root.is_dir():
        return CleanupResult()
    if database_path is not None:
        database_path = database_path.resolve()
    cutoff = retention_cutoff(now or datetime.now().astimezone(), months).timestamp()
    deleted, failed = [], []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            if _linked(directory) or not directory.resolve().is_relative_to(root):
                continue
            children = tuple(directory.iterdir())
        except OSError:
            failed.append(directory)
            continue
        for path in children:
            try:
                if _linked(path) or not path.resolve().is_relative_to(root):
                    continue
                info = path.stat()
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode) and info.st_mtime <= cutoff:
                    # Recheck both containment and timestamp just before removal.
                    if _linked(path) or not path.resolve().is_relative_to(root):
                        continue
                    if path.stat().st_mtime <= cutoff and not _is_storage_file(path, database_path):
                        path.unlink()
                        deleted.append(path)
            except OSError:
                failed.append(path)
    if deleted or failed:
        logging.getLogger(__name__).info("Output retention: %d removed, %d unavailable", len(deleted), len(failed))
    return CleanupResult(tuple(deleted), tuple(failed))
