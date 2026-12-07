"""Personal history displays user values rather than storage representations."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest

from src.domain.delivery_routing import DRIVER_KIND, ROUTING_EVENT_KIND, RoutingEvent, _routing_event_state
from src.domain.projections import roster_audit_changes
from src.domain.revisions import (
    AuditChange, ChangeOperation, EntityRef, HistoricalSnapshot, ImportBatch, RevisionActor,
    RevisionMetadata, RevisionRecord, RevisionSource,
)
from src.domain.roster import (
    CustomFieldDefinition, CustomFieldType, HouseholdDeliverySetting, InclusiveDateRange,
    Meal, Person, PersonProfile, RosterSnapshot,
)
from src.services.person_history import build_history_tables
from src.services.revision_history import build_revision_change_rows


STAMP = datetime(2026, 10, 21, tzinfo=UTC)


def _record(changes, number=0, **metadata):
    return RevisionRecord(RevisionMetadata(
        uuid4(), None, STAMP + timedelta(seconds=number), date(2026, 10, 21),
        RevisionActor("담당자", "test"), "수정", RevisionSource.UI, **metadata,
    ), tuple(changes))


@pytest.mark.parametrize("field_type,old,new,expected", [
    (CustomFieldType.TEXT, "종8080", "종9090", ("종8080", "종9090")),
    (CustomFieldType.TEXT, None, "종9090", ("", "종9090")),
    (CustomFieldType.TEXT, "종9090", None, ("종9090", "")),
    (CustomFieldType.NUMBER, 0, 3.5, ("0", "3.5")),
    (CustomFieldType.DATE, date(2026, 1, 1), date(2026, 2, 2), ("2026-01-01", "2026-02-02")),
])
def test_custom_history_unwraps_values_without_altering_record(field_type, old, new, expected):
    field = CustomFieldDefinition(uuid4(), "사용자 칼럼", field_type, 0)
    person = Person(uuid4(), PersonProfile("대상", custom_values={} if old is None else {field.definition_id: old}))
    before = RosterSnapshot(uuid4(), persons=(person,), custom_fields=(field,))
    after = replace(before, revision_id=uuid4(), persons=(replace(person, profile=replace(
        person.profile, custom_values={} if new is None else {field.definition_id: new},
    )),))
    record = _record(roster_audit_changes(before, after))
    original = repr(record)
    headings, rows = build_history_tables(after, HistoricalSnapshot(record.metadata.revision_id, {}), (record,))["정보 변경"]
    assert len(rows) == 1
    assert rows[0][headings.index("항목")] == "사용자 정의: 사용자 칼럼"
    assert (rows[0][headings.index("이전 값")], rows[0][headings.index("변경 값")]) == expected
    assert repr(record) == original


def test_personal_lunch_period_hides_undated_changes_and_distinguishes_unset_from_cleared():
    person = Person(uuid4(), PersonProfile("중식 대상"))
    roster = RosterSnapshot(uuid4(), persons=(person,))
    cleared = InclusiveDateRange()
    start = date(2026, 10, 21)
    records = []
    for number, period in enumerate((cleared, None, InclusiveDateRange(start), cleared,
                                     InclusiveDateRange(start, date(2026, 10, 30)), None)):
        updated = replace(roster, revision_id=uuid4(), persons=(replace(person, lunch_period=period),))
        records.append(_record(roster_audit_changes(roster, updated), number))
        roster = updated
    snapshot = HistoricalSnapshot(records[-1].metadata.revision_id, {})
    revisions = tuple(records)

    headings, rows = build_history_tables(roster, snapshot, revisions, person_id=person.person_id)["정보 변경"]
    item, old, new = (headings.index(key) for key in ("항목", "이전 값", "변경 값"))
    assert [(row[item], row[old], row[new]) for row in rows] == [
        ("중식 기간", "개인 중식 기간 미설정", "2026-10-21부터 · 종료일 없음"),
        ("중식 기간", "2026-10-21부터 · 종료일 없음", "중식 등록 해제"),
        ("중식 기간", "중식 등록 해제", "2026-10-21 ~ 2026-10-30"),
        ("중식 기간", "2026-10-21 ~ 2026-10-30", "개인 중식 기간 미설정"),
    ]

    legacy_headings, legacy_rows = build_history_tables(roster, snapshot, revisions)["정보 변경"]
    assert legacy_headings == headings
    unset, cleared = "개인 중식 기간 미설정", "중식 등록 해제"
    open_value = "2026-10-21부터 · 종료일 없음"
    closed_value = "2026-10-21 ~ 2026-10-30"
    full_history = [
        (unset, cleared), (cleared, unset), (unset, open_value),
        (open_value, cleared), (cleared, closed_value), (closed_value, unset),
    ]
    assert [(row[old], row[new]) for row in legacy_rows] == full_history
    assert [row[2:] for record in revisions for row in build_revision_change_rows(record, snapshot)] == [
        ("중식 기간", f"이전: {old_text}\n이후: {new_text}") for old_text, new_text in full_history
    ]


def test_delivery_history_shows_only_changed_meal_components_in_both_views():
    dinner = HouseholdDeliverySetting(Meal.DINNER, form="대체식")
    weekdays = replace(dinner, weekdays=(0, 2, 4))
    person = Person(uuid4(), PersonProfile("합성 대상"))
    roster = RosterSnapshot(uuid4(), persons=(person,))
    records = []
    for number, settings in enumerate(((), (dinner,), (weekdays,), (dinner,), (), None, (dinner,), None)):
        updated = replace(roster, revision_id=uuid4(), persons=(replace(person, delivery_settings=settings),))
        records.append(_record(roster_audit_changes(roster, updated), number))
        roster = updated
    snapshot = HistoricalSnapshot(records[-1].metadata.revision_id, {})
    original = repr(records)
    inherited = "가구 설정 사용"
    default = "별도 지정 없음 (기본 설정 사용)"
    inherited_form = "별도 지정 없음 (가구 설정 사용)"
    expected = [
        ("식종별 배송 설정", inherited, default),
        ("석식 제공 형태", "별도 지정 없음", "대체식"),
        ("석식 제공 요일", "기본 요일 사용", "월·수·금"),
        ("석식 제공 요일", "월·수·금", "기본 요일 사용"),
        ("석식 제공 형태", "대체식", "별도 지정 없음"),
        ("식종별 배송 설정", default, inherited),
        ("석식 제공 형태", inherited_form, "대체식"),
        ("석식 제공 형태", "대체식", inherited_form),
    ]

    headings, rows = build_history_tables(roster, snapshot, tuple(records), person_id=person.person_id)["정보 변경"]
    columns = tuple(headings.index(key) for key in ("항목", "이전 값", "변경 값"))
    assert [tuple(row[column] for column in columns) for row in rows] == expected
    for record, (label, old, new) in zip(records, expected, strict=True):
        assert build_revision_change_rows(record, snapshot) == (
            ("합성 대상", "", label, f"이전: {old}\n이후: {new}"),
        )
    assert repr(records) == original


def test_delivery_history_groups_only_changed_delivery_mapping_days_in_both_views():
    dinner = HouseholdDeliverySetting(Meal.DINNER, (0, 2, 4), "대체식", tuple(range(7)))
    person = Person(uuid4(), PersonProfile("합성 대상"), (dinner,))
    before = RosterSnapshot(uuid4(), persons=(person,))
    new_setting = replace(dinner, delivery_weekdays=(0, 1, 2, 3, 4, 4, 4))
    after = replace(before, revision_id=uuid4(), persons=(replace(person, delivery_settings=(new_setting,)),))
    record = _record(roster_audit_changes(before, after))
    snapshot = HistoricalSnapshot(record.metadata.revision_id, {})
    old, new = "토·일 제공 → 당일 배송", "토·일 제공 → 금 배송"

    _, rows = build_history_tables(after, snapshot, (record,), person_id=person.person_id)["정보 변경"]
    assert [row[6:9] for row in rows] == [("석식 배송 요일", old, new)]
    assert build_revision_change_rows(record, snapshot) == (
        ("합성 대상", "", "석식 배송 요일", f"이전: {old}\n이후: {new}"),
    )


def test_driver_history_keeps_grouped_row_without_unchanged_meal_or_raw_fields():
    person = Person(uuid4(), PersonProfile("합성 대상"))
    roster = RosterSnapshot(uuid4(), persons=(person,))
    old_driver, new_driver, other_driver = uuid4(), uuid4(), uuid4()
    drivers = {EntityRef(DRIVER_KIND, identifier): {"name": name, "telephone": ""}
               for identifier, name in ((old_driver, "이전 기사"), (new_driver, "변경 기사"), (other_driver, "그대로"))}
    event = RoutingEvent(uuid4(), person.person_id, date(2026, 10, 21), 1,
                         {Meal.DINNER: old_driver, Meal.LUNCH: other_driver})
    updated = replace(event, driver_ids={Meal.DINNER: new_driver, Meal.LUNCH: other_driver})
    record = _record((AuditChange(ROUTING_EVENT_KIND, event.event_id, ChangeOperation.UPDATE,
                                  _routing_event_state(event), _routing_event_state(updated)),))
    snapshot = HistoricalSnapshot(record.metadata.revision_id, drivers)

    _, rows = build_history_tables(roster, snapshot, (record,), person_id=person.person_id)["식종 변경"]
    assert [row[5:9] for row in rows] == [("식종별", "배송담당", "석식: 이전 기사", "석식: 변경 기사")]
    assert [row[2:] for row in build_revision_change_rows(record, snapshot)] == [
        ("배송담당", "이전: 석식: 이전 기사\n이후: 석식: 변경 기사"),
    ]


def test_distinct_jurisdiction_records_keep_rows_and_resolve_real_previous_value():
    person = Person(uuid4(), PersonProfile("대상", jurisdiction="기존동"))
    roster = RosterSnapshot(uuid4(), persons=(person,))
    initial = _record(roster_audit_changes(None, roster))
    batch = ImportBatch(uuid4(), initial.metadata.revision_id, "synthetic.xlsx", "0" * 64,
                        0, "명단", "synthetic", {}, date(2026, 10, 1))
    initial = replace(initial, metadata=replace(initial.metadata, source=RevisionSource.IMPORT,
                      decisions={"import_purpose": "database"}), import_batch=batch)
    records = [initial]
    for number, day, value in ((1, date(2026, 10, 15), "위례동"),
                               (2, date(2026, 11, 1), "예약동"),
                               (3, date(2026, 10, 21), "위례동")):
        event = RoutingEvent(uuid4(), person.person_id, day, number, {}, jurisdiction=value)
        records.append(_record((AuditChange(ROUTING_EVENT_KIND, event.event_id, ChangeOperation.INSERT,
                                           None, _routing_event_state(event)),), number))
    snapshot = HistoricalSnapshot(records[-1].metadata.revision_id, {})
    headings, rows = build_history_tables(roster, snapshot, tuple(records), person_id=person.person_id)["정보 변경"]
    assert len(rows) == 3
    assert [(row[headings.index("이전 값")], row[headings.index("변경 값")]) for row in rows] == [
        ("기존동", "위례동"), ("위례동", "예약동"), ("위례동", "위례동"),
    ]
    assert len({row[headings.index("변경번호")] for row in rows}) == 3
