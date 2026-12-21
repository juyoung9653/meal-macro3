"""Vacation-scoped lunch registrations for incremental roster imports."""

from dataclasses import replace
from datetime import date
from enum import StrEnum

from src.domain.roster import InclusiveDateRange, Meal, MealEnrollment
from src.domain.school_vacation_scope import school_vacation_scope, subtract_date_ranges


class LunchDuplicatePolicy(StrEnum):
    KEEP = "keep"
    UPDATE = "update"


def apply_vacation_periods(current, candidate, person_ids, entry, calendar, policy, *, entries=()):
    """Replace only this vacation; retain other finite vacation registrations."""
    updates = {}
    skipped = set()
    enrollments = list(current.enrollments)
    scopes = {}
    for pid in sorted(person_ids, key=str):
        person = candidate.person(pid)
        school_name = person.profile.school_name
        rows = entry.school_rows(school_name) if school_name else ()
        if not rows:
            raise ValueError(
                f"{person.profile.name}: 선택한 방학 기록에 학교 일정이 없습니다. "
                "학교명과 선택한 방학 파일을 확인해주세요.")
        schedule = calendar.schedule_for(school_name)
        school_key = schedule.normalized_school_name
        if school_key not in scopes:
            scopes[school_key] = school_vacation_scope(schedule, entry, entries).effective_periods
        scope = scopes[school_key]
        matching = [item for item in current.enrollments
                    if item.person_id == pid and item.meal is Meal.LUNCH]
        # Unbounded legacy registrations are not a confirmed vacation.
        if policy is LunchDuplicatePolicy.KEEP and any(
            item.period.starts_on is not None and item.period.ends_on is not None
            and any(item.period.overlaps(window) for window in scope)
            for item in matching
        ):
            skipped.add(pid)
            continue
        periods = []
        for window in scope:
            days = [item.service_on for item in schedule.days if window.contains(item.service_on)
                    and calendar.vendor_service_available(person.profile, item.service_on)]
            if days:
                periods.append(InclusiveDateRange(days[0], days[-1]))
        if not periods:
            raise ValueError(
                f"{person.profile.name}: 선택한 방학에 받을 수 있는 중식 날짜가 없습니다. "
                "학교 일정의 중식 기간과 학년 예외를 확인해주세요.")
        updates[pid] = tuple(periods)
        for item in matching:
            old = item.period
            cuts = tuple(window for window in scope if old.overlaps(window))
            if not cuts:
                continue
            enrollments.remove(item)
            if old.ends_on is None:
                # Close legacy unbounded registration at the first selected vacation date.
                cuts = (InclusiveDateRange(cuts[0].starts_on, date.max),)
            enrollments.extend(replace(item, period=part) for part in subtract_date_ranges((old,), cuts))
        enrollments.extend(MealEnrollment(pid, Meal.LUNCH, period) for period in periods)
    people = []
    for person in candidate.persons:
        periods = updates.get(person.person_id)
        if periods:
            person = replace(person, lunch_period=InclusiveDateRange(periods[0].starts_on, periods[-1].ends_on))
        people.append(person)
    return replace(candidate, enrollments=tuple(enrollments), persons=tuple(people)), updates, skipped
