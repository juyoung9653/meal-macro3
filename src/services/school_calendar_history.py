"""Stored school-workbook rows for browsing accumulated vacation imports."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from uuid import UUID

from src.domain.entitlements import SchoolLunchMark
from src.domain.roster import InclusiveDateRange
from src.domain.school_calendar import normalize_school_name
from src.domain.school_vacation_scope import SchoolVacationScopeOverride, merge_date_ranges
from src.importing.school_calendar import SchoolVacationRow


@dataclass(frozen=True)
class SchoolCalendarImportEntry:
    revision_id: UUID
    display_code: str
    recorded_at: datetime
    filename: str
    rows: tuple[SchoolVacationRow, ...]
    scope_overrides: tuple[SchoolVacationScopeOverride, ...] = ()
    legacy_edit_periods: dict[str, tuple[InclusiveDateRange, ...]] = field(default_factory=dict, repr=False)

    @property
    def period(self):
        return InclusiveDateRange(min(row.starts_on for row in self.rows),
                                  max(row.ends_on for row in self.rows))

    @property
    def label(self):
        period = self.period
        return f"{period.starts_on:%Y.%m.%d} ~ {period.ends_on:%Y.%m.%d} · {self.filename} · {self.display_code}"

    def school_rows(self, school_name):
        key = normalize_school_name(school_name)
        return tuple(row for row in self.rows if normalize_school_name(row.school_name) == key)


def school_calendar_import_history(database, revision_id):
    from types import SimpleNamespace
    from src.domain.revision_visibility import effective_history_revisions
    from .school_calendar_delete import deleted_import_ids
    history = effective_history_revisions(tuple(
        SimpleNamespace(metadata=database.revision_metadata(item))
        for item in database.branch_revision_ids(revision_id)
    ))
    active = frozenset(record.metadata.revision_id for record in history)
    deleted = deleted_import_ids(database.snapshot(revision_id))
    overrides, legacy = _vacation_scope_history(history)
    entries = []
    for batch in database.import_batches(source_kind="school-calendar-xlsx"):
        if batch.revision_id not in active or str(batch.revision_id) in deleted:
            continue
        rows = tuple(SchoolVacationRow(
            int(item["source_row"]), str(item["school_name"]),
            date.fromisoformat(str(item["starts_on"])), SchoolLunchMark(item["starts_on_mark"]),
            date.fromisoformat(str(item["ends_on"])), SchoolLunchMark(item["ends_on_mark"]),
            item.get("note"),
        ) for item in batch.decisions.get("school_rows", ()))
        if rows:
            entries.append(SchoolCalendarImportEntry(
                batch.revision_id, database.revision_display_code(batch.revision_id),
                database.revision_metadata(batch.revision_id).recorded_at,
                batch.source_filename, rows, overrides.get(batch.revision_id, ()), legacy,
            ))
    return tuple(entries)


def _vacation_scope_history(history):
    overrides = defaultdict(list)
    legacy = defaultdict(list)
    order = 0
    for record in history:
        decisions = record.metadata.decisions.get("school_calendar_edit")
        if not decisions:
            continue
        for item in decisions.get("vacation_scopes", ()):
            order += 1
            revision_id = UUID(item["calendar_revision_id"])
            overrides[revision_id].append(SchoolVacationScopeOverride(
                revision_id, item["school_name"], tuple(_read_period(period) for period in item["periods"]), order=order
            ))
        for school in decisions.get("schools", ()):
            if not school.get("school_name"):
                continue
            key = normalize_school_name(school["school_name"])
            for period in school.get("changed_periods", ()):
                after = period.get("after", {})
                if (period.get("starts_on") and period.get("ends_on")
                        and (after.get("mark") == SchoolLunchMark.VENDOR_REQUIRED.value
                             or after.get("grades_without_school_meal"))):
                    legacy[key].append(_read_period(period))
    return (
        {key: tuple(items) for key, items in overrides.items()},
        {key: merge_date_ranges(periods) for key, periods in legacy.items()},
    )


def _read_period(period):
    return InclusiveDateRange(date.fromisoformat(period["starts_on"]),
                              date.fromisoformat(period["ends_on"]))
