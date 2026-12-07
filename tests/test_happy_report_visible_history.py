from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest

from src.desktop_v2.ledger_reader import load_revision_chain
from src.domain.daily_report_choices import ReportRemarkOptions
from src.domain.document_column_mappings import MAPPING_ENTITY_KIND, mapping_entity_id
from src.domain.meal_history_cancellation import MealHistoryTarget, build_meal_history_cancellation
from src.domain.projections import STATUS_EVENT_KIND, roster_from_historical_snapshot, roster_entity_states, status_event_audit_change
from src.domain.revisions import (
    AuditChange, ChangeOperation, EntityRef, HistoricalSnapshot, ImportBatch,
    RevisionActor, RevisionMetadata, RevisionRecord, RevisionSource,
)
from src.domain.roster import CustomFieldDefinition, CustomFieldType, InclusiveDateRange, Meal
from src.domain.status import MealStatus, StatusEvent
from src.generators.happy_delivery_report import build_happy_report_workbook
from src.services.happy_delivery_report import prepare_happy_report_data
from src.services.revision_restore import restore_revision
from src.storage.database_session import DatabaseSession
from tests.test_happy_delivery_report import paths
from tests.test_sqlite_delivery_report_service import _snapshot


DAY = date(2028, 2, 29)
STAMP = datetime(2028, 3, 3, tzinfo=UTC)  # Late, backdated changes.
ACTOR = RevisionActor("합성 담당자", "synthetic")


def metadata(revision_id, parent=None, *, source=RevisionSource.UI, decisions=None):
    return RevisionMetadata(revision_id, parent, STAMP, DAY, ACTOR, "합성 기록", source,
                            decisions=decisions or {})


def roster_source(count=2):
    snapshot, ids = _snapshot(people=count, meals=(Meal.DINNER, Meal.LUNCH))
    roster = roster_from_historical_snapshot(snapshot)
    return HistoricalSnapshot(snapshot.revision_id, roster_entity_states(replace(
        roster, enrollments=tuple(replace(item, period=InclusiveDateRange(DAY)) for item in roster.enrollments),
    ))), ids


def prepare(snapshot, *, end=DAY, **kwargs):
    return prepare_happy_report_data(snapshot, DAY, end, (Meal.DINNER,), **kwargs)


def test_ordinary_import_and_bare_enrollments_do_not_make_auto_history():
    snapshot, (person, _) = roster_source()
    assert all(not row.dinner_note for row in prepare(snapshot).reports[0].rows)
    event = StatusEvent(uuid4(), snapshot.revision_id, person, Meal.DINNER, MealStatus.DELIVERY,
                        InclusiveDateRange(DAY), STAMP)
    change = status_event_audit_change(event)
    imported = RevisionRecord(
        metadata(snapshot.revision_id, source=RevisionSource.IMPORT, decisions={"import_purpose": "database"}),
        (change,), ImportBatch(uuid4(), snapshot.revision_id, "synthetic.xlsx", "0" * 64, 1,
                               "합성 명단", "synthetic", {}, DAY),
    )
    snapshot = HistoricalSnapshot(snapshot.revision_id, {
        **snapshot.entities, EntityRef(STATUS_EVENT_KIND, event.event_id): change.after,
    })
    report, = prepare(snapshot, revisions=(imported,)).reports
    assert report.dinner_total == 2
    assert all(not row.dinner_note for row in report.rows)


@pytest.mark.parametrize("status, label", [(MealStatus.PAUSED, "일시중지 2/29"), (MealStatus.STOPPED, "중지 2/29~")])
def test_historical_report_uses_visible_actions_before_and_after_cancellation_and_restore(tmp_path, status, label):
    initial, (first, second) = roster_source()
    with DatabaseSession.create(tmp_path / "synthetic.sqlite3", "test-password",
                                backup_directory=tmp_path / "backups") as session:
        session.append_revision(RevisionRecord(metadata(initial.revision_id), tuple(
            AuditChange(ref.entity_kind, ref.entity_id, ChangeOperation.INSERT, None, state)
            for ref, state in initial.entities.items())))
        action_id = uuid4()
        events = tuple(StatusEvent(uuid4(), action_id, person, meal, item_status,
                                   InclusiveDateRange(DAY, DAY if item_status is MealStatus.PAUSED else None), STAMP)
                       for person, meal, item_status in ((first, Meal.DINNER, status),
                                                       (second, Meal.DINNER, MealStatus.DELIVERY),
                                                       (second, Meal.LUNCH, MealStatus.PAUSED)))
        session.append_revision(RevisionRecord(metadata(action_id, initial.revision_id),
                                                tuple(map(status_event_audit_change, events))))

        def read(rid):
            return prepare(session.database.snapshot(rid), end=DAY + timedelta(days=1),
                           revisions=load_revision_chain(session.database, rid)).reports

        before, _ = read(initial.revision_id)
        assert before.dinner_total == 2 and all(not row.dinner_note for row in before.rows)
        action, following = read(action_id)
        rows = {row.route.region: row for row in action.rows}
        assert (action.dinner_total, rows["정자동"].dinner, rows["수내동"].dinner) == (1, 0, 1)
        assert rows["정자동"].dinner_note == f"{label}\n정자동(아동1)"
        assert rows["수내동"].dinner_note == "배송 2/29~\n수내동(아동2)"
        assert any("복원" in row.dinner_note for row in following.rows) is (status is MealStatus.PAUSED)

        _, cancel = build_meal_history_cancellation(
            session.database.snapshot(action_id), load_revision_chain(session.database, action_id),
            MealHistoryTarget(action_id, STATUS_EVENT_KIND, events[0].event_id), actor=ACTOR,
            recorded_at=STAMP + timedelta(minutes=1), revision_id=uuid4(),
        )
        session.append_revision(cancel)
        cancelled_id = cancel.metadata.revision_id
        cancelled, _ = read(cancelled_id)
        assert cancelled.dinner_total == 2 and all(label not in row.dinner_note for row in cancelled.rows)
        assert read(action_id)[0] == action
        restored_id = restore_revision(session, action_id, cancelled_id, ACTOR).revision_id
        assert read(restored_id)[0] == action


def test_priority_notes_separate_same_name_in_two_regions():
    snapshot, _ = roster_source(3)
    roster = roster_from_historical_snapshot(snapshot)
    people = tuple(replace(person, profile=replace(person.profile, name="동명이인", note="합성 비고"))
                   for person in roster.persons)
    snapshot = HistoricalSnapshot(snapshot.revision_id, roster_entity_states(replace(roster, persons=people)))
    report, = prepare(snapshot, remark_options=ReportRemarkOptions(columns=("note",))).reports
    assert {row.route.region: (row.dinner, row.dinner_note) for row in report.rows} == {
        "정자동": (1, "합성 비고\n(동명이인)"),
        "수내동": (2, "합성 비고\n(동명이인, 동명이인)"),
    }


def add_statuses(snapshot, changes):
    entities = dict(snapshot.entities)
    for person_id, meal, status in changes:
        event = StatusEvent(uuid4(), snapshot.revision_id, person_id, meal, status,
                            InclusiveDateRange(DAY, DAY if status is MealStatus.PAUSED else None), STAMP)
        change = status_event_audit_change(event)
        entities[EntityRef(STATUS_EVENT_KIND, event.event_id)] = change.after
    return HistoricalSnapshot(snapshot.revision_id, entities)


def test_address_note_lists_only_the_changed_meal_recipient_in_combined_workbook():
    meals = (Meal.BREAKFAST, Meal.DINNER)
    source, ids = _snapshot(people=6, meals=meals)
    paused, *others = ids
    roster = roster_from_historical_snapshot(source)
    people = []
    for index, person_id in enumerate(ids, 1):
        person = roster.person(person_id)
        people.append(replace(person, profile=replace(person.profile, road_address=f"합성로 {index}")))
    source = HistoricalSnapshot(source.revision_id, roster_entity_states(replace(roster, persons=tuple(people))))
    source = add_statuses(source, ((paused, Meal.DINNER, MealStatus.PAUSED),))
    baseline = prepare_happy_report_data(source, DAY, DAY, meals)
    result = prepare_happy_report_data(source, DAY, DAY, meals,
                                      remark_options=ReportRemarkOptions(columns=("address",)))
    report, = result.reports
    assert result.shipments == baseline.shipments
    assert (report.breakfast_total, report.dinner_total) == (6, 5)
    assert {(row.route.region, row.breakfast, row.dinner, row.dinner_packages) for row in report.rows} == {
        (row.route.region, row.breakfast, row.dinner, row.dinner_packages) for row in baseline.reports[0].rows
    }
    assert all(not row.breakfast_note for row in report.rows)
    book = build_happy_report_workbook(result.reports, paths())
    try:
        notes = "\n".join(str(cell.value) for cell in book.active["I"] if cell.value)
        assert notes.count("합성로") == 1
        assert "합성로 1\n(아동1)" in notes
        assert "일시중지 2/29\n정자동(아동1)" in notes
        assert all(roster.person(person_id).profile.name not in notes for person_id in others)
    finally:
        book.close()


@pytest.mark.parametrize("column_name", [None, "구주소", "구주소2", "구주소 [2]", "관리코드"])
def test_detail_and_custom_address_priorities_include_an_address_only_region(column_name):
    source, ids = _snapshot(people=2, meals=(Meal.DINNER,))
    paused = ids[0]
    roster = roster_from_historical_snapshot(source)
    field = CustomFieldDefinition(uuid4(), column_name, CustomFieldType.TEXT, 0) if column_name else None
    people = []
    for index, person_id in enumerate(ids, 1):
        person = roster.person(person_id)
        people.append(replace(person, profile=replace(person.profile,
            detail_address=f"합성 {index}호", note=f"다른 비고 {index}",
            custom_values={field.definition_id: f"합성 {index}호"} if field else {},
        )))
    source = HistoricalSnapshot(source.revision_id, roster_entity_states(replace(
        roster, persons=tuple(people), custom_fields=(field,) if field else (),
    )))
    address = f"custom:{field.definition_id}" if field else "detail_address"
    mapping_snapshot = None
    if column_name == "관리코드":
        mapping_snapshot = HistoricalSnapshot(source.revision_id, {
            **source.entities, EntityRef(MAPPING_ENTITY_KIND, mapping_entity_id("행복도시락", "daily_report")): {
                "policy_version": 2, "profile": "행복도시락", "document_kind": "daily_report", "version": 1,
                "overrides": {}, "fallbacks": {"address": address},
                "changed_in_revision_id": str(source.revision_id),
            },
        })
    source = add_statuses(source, ((paused, Meal.DINNER, MealStatus.PAUSED),))
    report, = prepare(source, mapping_snapshot=mapping_snapshot,
                      remark_options=ReportRemarkOptions(columns=(address, "note"))).reports
    rows = {row.route.region: row for row in report.rows}
    assert (report.dinner_total, rows["정자동"].dinner, rows["정자동"].dinner_packages) == (1, 0, "")
    assert "합성 1호\n(아동1)" in rows["정자동"].dinner_note
    assert rows["수내동"].dinner_note == ""
    assert rows["수내동"].dinner == 1
    report, = prepare(source, mapping_snapshot=mapping_snapshot,
                      remark_options=ReportRemarkOptions(columns=("note", address))).reports
    assert {row.route.region: row.dinner_note for row in report.rows} == {
        "정자동": "일시중지 2/29\n정자동(아동1)",
        "수내동": "다른 비고 2\n(아동2)",
    }


@pytest.mark.parametrize("shared_person", (True, False))
def test_combined_sheet_deduplicates_addresses_by_person_and_keeps_lunch_separate(shared_person):
    meals = (Meal.BREAKFAST, Meal.DINNER, Meal.LUNCH)
    source, (first, second) = _snapshot(people=2, meals=meals)
    roster = roster_from_historical_snapshot(source)
    people = tuple(replace(person, profile=replace(person.profile,
        name="동명이인", jurisdiction="가상동", road_address="합성로 1")) for person in roster.persons)
    mapping_ref = EntityRef(MAPPING_ENTITY_KIND, mapping_entity_id("행복도시락", "daily_report"))
    source = HistoricalSnapshot(source.revision_id, {
        **roster_entity_states(replace(roster, persons=people)),
        mapping_ref: {
            "policy_version": 2, "profile": "행복도시락", "document_kind": "daily_report", "version": 1,
            "overrides": {"note": ""}, "fallbacks": {}, "changed_in_revision_id": str(source.revision_id),
        },
    })
    source = add_statuses(source, (
        (first, Meal.BREAKFAST, MealStatus.DELIVERY),
        (first if shared_person else second, Meal.DINNER, MealStatus.DELIVERY),
        (first, Meal.LUNCH, MealStatus.DELIVERY),
    ))
    result = prepare_happy_report_data(source, DAY, DAY, meals,
                                      remark_options=ReportRemarkOptions(columns=("address",)))
    row, = result.reports[0].rows
    address_note = "합성로 1\n(동명이인)"
    assert row.dinner_note == (address_note if shared_person else f"{address_note}\n{address_note}")
    assert row.lunch_note == address_note


def test_address_and_action_can_be_the_only_row_when_everyone_is_stopped():
    meals = (Meal.BREAKFAST, Meal.DINNER)
    options = ReportRemarkOptions(columns=("address",))
    source, (person_id,) = _snapshot(meals=meals)
    roster = roster_from_historical_snapshot(source)
    person, = roster.persons
    person = replace(person, profile=replace(person.profile, road_address="합성로 1"))
    source = HistoricalSnapshot(source.revision_id, roster_entity_states(replace(roster, persons=(person,))))
    source = add_statuses(source, ((person_id, Meal.DINNER, MealStatus.STOPPED),))
    assert prepare(source).reports[0].rows == ()
    result = prepare(source, remark_options=options)
    row, = result.reports[0].rows
    assert result.shipments == ()
    assert not row.dinner and not row.dinner_packages
    assert row.dinner_note == "합성로 1\n(아동1)\n중지 2/29~\n정자동(아동1)"

    source = add_statuses(source, ((person_id, Meal.BREAKFAST, MealStatus.PAUSED),))
    combined = prepare_happy_report_data(source, DAY, DAY, meals, remark_options=options)
    row, = combined.reports[0].rows
    assert combined.shipments == ()
    assert row.dinner_note == (
        "합성로 1\n(아동1)\n일시중지 2/29\n정자동(아동1)\n중지 2/29~\n정자동(아동1)"
    )
