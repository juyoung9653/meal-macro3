"""Resolve the reviewed school dates that belong to a saved vacation."""

from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from .entitlements import SchoolLunchMark
from .roster import InclusiveDateRange
from .school_calendar import normalize_school_name


@dataclass(frozen=True)
class SchoolVacationScopeOverride:
    calendar_revision_id: UUID
    school_name: str
    periods: tuple[InclusiveDateRange, ...]
    order: int = 0

    def manifest(self):
        return {
            "calendar_revision_id": str(self.calendar_revision_id),
            "school_name": self.school_name,
            "periods": [
                {"starts_on": period.starts_on.isoformat(), "ends_on": period.ends_on.isoformat()}
                for period in self.periods
            ],
        }


@dataclass(frozen=True)
class SchoolVacationScope:
    original_periods: tuple[InclusiveDateRange, ...]
    editable_periods: tuple[InclusiveDateRange, ...]
    effective_periods: tuple[InclusiveDateRange, ...]


def school_vacation_scope(schedule, entry, entries=(), *, overrides=()):
    """Keep the original dates and any extensions assigned to this vacation."""
    school_key = schedule.normalized_school_name
    records = {item.revision_id: item for item in (*entries, entry)}
    originals = {
        revision_id: merge_date_ranges(
            InclusiveDateRange(row.starts_on, row.ends_on)
            for row in item.school_rows(schedule.school_name)
        )
        for revision_id, item in records.items()
    }
    original = originals[entry.revision_id]
    if not original:
        return SchoolVacationScope((), (), ())

    stored = sorted(
        (override for item in records.values() for override in item.scope_overrides),
        key=lambda item: item.order,
    )
    applicable = tuple(
        override for override in (*stored, *overrides)
        if override.calendar_revision_id in originals
        and originals[override.calendar_revision_id]
        and normalize_school_name(override.school_name) == school_key
    )
    extensions = {}
    for revision_id in records:
        extensions[revision_id] = merge_date_ranges(
            period
            for override in applicable
            if override.calendar_revision_id == revision_id
            for period in override.periods
        )
    active_days = tuple(item.service_on for item in schedule.days
                        if item.rule.mark is SchoolLunchMark.VENDOR_REQUIRED
                        or item.rule.grades_without_school_meal)

    # Shared original dates behave as before. Extensions may reach the edge of
    # the next vacation, but cannot take over that vacation's active dates.
    previous_and_next = [period for key, periods in originals.items() if key != entry.revision_id
                         for period in periods]
    for day in active_days:
        owner = next(
            (item.calendar_revision_id for item in reversed(applicable) if _contains(item.periods, day)),
            None,
        )
        if owner is not None and owner != entry.revision_id:
            previous_and_next.append(InclusiveDateRange(day, day))
    blocked = subtract_date_ranges(merge_date_ranges(previous_and_next), original)
    editable = tuple(
        period for period in subtract_date_ranges(schedule.covered_periods, blocked)
        if any(period.overlaps(source) for source in original)
    )
    assigned = {key: merge_date_ranges((*periods, *extensions[key]))
                for key, periods in originals.items()}
    known = merge_date_ranges(period for periods in assigned.values() for period in periods)
    legacy = _unambiguous_legacy_extensions(
        active_days, entry.legacy_edit_periods.get(school_key, ()), known, assigned, entry.revision_id
    )
    effective = merge_date_ranges(
        overlap
        for period in (*assigned[entry.revision_id], *legacy)
        for allowed in editable
        if (overlap := _intersection(period, allowed)) is not None
    )
    return SchoolVacationScope(original, editable, effective)


def merge_date_ranges(periods):
    """Merge overlapping and consecutive bounded date ranges."""
    merged = []
    for period in sorted(periods, key=lambda item: (item.starts_on, item.ends_on)):
        if merged and period.starts_on.toordinal() <= merged[-1].ends_on.toordinal() + 1:
            last = merged[-1]
            merged[-1] = InclusiveDateRange(last.starts_on, max(last.ends_on, period.ends_on))
        else:
            merged.append(period)
    return tuple(merged)


def subtract_date_ranges(periods, excluded):
    """Carve bounded exclusions out of ranges, preserving open ends."""
    remaining = tuple(periods)
    for cut in excluded:
        pieces = []
        for period in remaining:
            if not period.overlaps(cut):
                pieces.append(period)
                continue
            if (period.starts_on or date.min) < cut.starts_on:
                pieces.append(InclusiveDateRange(period.starts_on, cut.starts_on - timedelta(days=1)))
            if (period.ends_on or date.max) > cut.ends_on:
                pieces.append(InclusiveDateRange(cut.ends_on + timedelta(days=1), period.ends_on))
        remaining = tuple(pieces)
    return remaining


def _unambiguous_legacy_extensions(active_days, legacy, known, assigned, selected_id):
    days = [day for day in active_days if _contains(legacy, day) and not _contains(known, day)]
    runs = []
    for day in days:
        if runs and day in _neighbor_dates(runs[-1].ends_on, 1):
            runs[-1] = InclusiveDateRange(runs[-1].starts_on, day)
        else:
            runs.append(InclusiveDateRange(day, day))
    result = []
    for run in runs:
        before = _neighbor_dates(run.starts_on, -1)
        after = _neighbor_dates(run.ends_on, 1)
        owners = {key for key, periods in assigned.items()
                  if any(_contains(periods, day) for day in (*before, *after))}
        if owners == {selected_id}:
            periods = assigned[selected_id]
            start = next((day + timedelta(days=1) for day in before if _contains(periods, day)), run.starts_on)
            end = next((day - timedelta(days=1) for day in after if _contains(periods, day)), run.ends_on)
            result.append(InclusiveDateRange(start, end))
    return tuple(result)


def _neighbor_dates(day, direction):
    """Return dates through the first weekday on the given side of a date."""
    days = []
    ordinal = day.toordinal() + direction
    while 1 <= ordinal <= date.max.toordinal():
        neighbor = date.fromordinal(ordinal)
        days.append(neighbor)
        if neighbor.weekday() < 5:
            break
        ordinal += direction
    return tuple(days)


def _contains(periods, value):
    return any(period.contains(value) for period in periods)


def _intersection(first, second):
    start = max(first.starts_on, second.starts_on)
    end = min(first.ends_on, second.ends_on)
    return InclusiveDateRange(start, end) if start <= end else None
