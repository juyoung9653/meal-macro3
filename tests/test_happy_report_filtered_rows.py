from datetime import UTC, date, datetime, timedelta
from dataclasses import replace
from uuid import uuid4

import pytest
from openpyxl import load_workbook

from src.desktop_v2.document_generation import DocumentGenerationController
from src.desktop_v2.document_hub import DocumentAction
from src.desktop_v2.document_meal import DocumentMealSelection
from src.desktop_v2.document_output import DocumentOutputMode, next_available_document_output
from src.desktop_v2.document_period import DocumentPeriodSelection
from src.domain.daily_report_choices import ReportRemarkOptions
from src.domain.document_templates import DOCUMENT_TEMPLATE_SETTING_KIND, DocumentTemplateProfile
from src.domain.projections import roster_from_historical_snapshot, roster_entity_states, status_event_state
from src.domain.revisions import AuditChange, ChangeOperation, EntityRef, HistoricalSnapshot
from src.domain.roster import HouseholdDeliverySetting, InclusiveDateRange, Meal
from src.domain.status import MealStatus, StatusEvent
from src.generators.happy_delivery_report import make_happy_report_publication
from src.services.happy_delivery_report import prepare_happy_report_data
from src.storage.database_session import DatabaseSession
from tests.test_desktop_v2_document_generation import _Messages, _initial_revision
from tests.test_happy_delivery_report import paths
from tests.test_sqlite_delivery_report_service import _snapshot


DAY = date(2028, 2, 29)


def pause(source, person, meal, day=DAY):
    event = StatusEvent(uuid4(), source.revision_id, person, meal, MealStatus.PAUSED,
                        InclusiveDateRange(day, day), datetime(2028, 2, 1, tzinfo=UTC))
    return HistoricalSnapshot(source.revision_id, {
        **source.entities, EntityRef("status.event", event.event_id): status_event_state(event),
    })


def test_all_lunch_paused_publishes_empty_sheet_and_records_its_template(tmp_path):
    source, (person,) = _snapshot(meals=(Meal.LUNCH, Meal.DINNER))
    initial = _initial_revision(DocumentTemplateProfile.HAPPY_LUNCHBOX)
    source = pause(replace(source, revision_id=initial.metadata.revision_id), person, Meal.LUNCH)
    template = next(change for change in initial.changes if change.entity_kind == DOCUMENT_TEMPLATE_SETTING_KIND)
    changes = [AuditChange(key.entity_kind, key.entity_id, ChangeOperation.INSERT, None, state)
               for key, state in source.entities.items()]
    with DatabaseSession.create(tmp_path / "synthetic.sqlite3", "test-password",
                                backup_directory=tmp_path / "backups") as session:
        session.append_revision(replace(initial, changes=(*changes, template)))
        revision = session.database.revision_summaries()[0]
        period = DocumentPeriodSelection(DocumentAction.DELIVERY_REPORT, revision, DAY, Meal.LUNCH, DAY, DAY)
        controller = DocumentGenerationController(session, message_box=_Messages, actor_provider=lambda: initial.metadata.actor)
        for meals in ((Meal.LUNCH,), (Meal.LUNCH, Meal.DINNER)):
            selection = next_available_document_output(DocumentMealSelection(period, meals), tmp_path,
                                                       DocumentOutputMode.SAVED_DEFAULT)
            outcome = controller.run(selection)
            assert outcome.completed
            book = load_workbook(outcome.result.verify_file())
            try:
                expected = ["28.02.29", "중식_28.02.29"] if Meal.DINNER in meals else ["중식_28.02.29"]
                assert book.sheetnames == expected
                lunch = book["중식_28.02.29"]
                assert lunch["A4"].value == "합계"
                assert lunch["D4"].value is None
                if Meal.DINNER in meals:
                    assert book["28.02.29"]["E4"].value == 1
            finally:
                book.close()
            run = next(run for run in session.database.document_runs() if run.output_filename == selection.filename)
            assert set(run.template_manifest["templates"]) == ({"dinner", "lunch"} if Meal.DINNER in meals else {"lunch"})


@pytest.mark.parametrize("include_excluded", [False, True])
@pytest.mark.parametrize("meals", [(Meal.LUNCH,), (Meal.DINNER,), (Meal.LUNCH, Meal.DINNER)])
def test_excluded_driver_note_shows_regions_without_increasing_counts(tmp_path, include_excluded, meals):
    source, ids = _snapshot(people=3, meals=(Meal.LUNCH, Meal.DINNER))
    roster = roster_from_historical_snapshot(source)
    people = tuple(replace(person, profile=replace(person.profile, jurisdiction=person.profile.name + "동"),
                           delivery_settings=(HouseholdDeliverySetting(Meal.LUNCH, form="박스"),))
                   if person.person_id != ids[0] else person for person in roster.persons)
    roster = replace(roster, persons=people, assignments=tuple(replace(assignment, driver="박스기사")
        if assignment.person_id != ids[0] else assignment for assignment in roster.assignments))
    # The same two people are counted at dinner, and can only contribute a note at lunch.
    source = HistoricalSnapshot(source.revision_id, roster_entity_states(roster))
    options = ReportRemarkOptions(separate_forms=("박스",), include_excluded_deliveries=include_excluded)
    data = prepare_happy_report_data(source, DAY, DAY, meals, delivery_forms=(None,), remark_options=options)
    output = tmp_path / "forms.xlsx"
    make_happy_report_publication(data.reports, output, paths())
    book = load_workbook(output, rich_text=True)
    try:
        if Meal.LUNCH in meals:
            lunch = book["중식_28.02.29"]
            assert data.reports[0].lunch_total == 1
            assert sum(c.value for c in lunch["D"] if type(c.value) is int) == 1
            box_rows = {lunch.cell(r, 3).value: r for r in range(4, lunch.max_row)
                        if lunch.cell(r, 3).value in ("아동2동", "아동3동")}
            assert len(box_rows) == 2 * int(include_excluded)
            if include_excluded:
                first, last = (box_rows[area] for area in ("아동2동", "아동3동"))
                assert lunch.cell(first, 2).value == "박스기사"
                assert {f"B{first}:B{last}", f"I{first}:I{last}"} <= {
                    str(item) for item in lunch.merged_cells.ranges}
                assert str(lunch.cell(first, 9).value) == "박스 별도\n(아동2)\n박스 별도\n(아동3)"
                assert lunch.cell(last, 9).value is None
                for r in (first, last):
                    assert all(lunch.cell(r, c).value is None for c in (4, 6, 7, 8, 10))
        if Meal.DINNER in meals:
            dinner = book["28.02.29"]
            assert sum(c.value for c in dinner["E"] if type(c.value) is int) == 3
            assert all("박스 별도" not in str(c.value) for c in dinner["I"])
    finally:
        book.close()


def test_status_note_counts_people_with_same_name_and_excludes_unselected_forms():
    source, ids = _snapshot(people=3, meals=(Meal.DINNER,))
    roster = roster_from_historical_snapshot(source)
    people = tuple(replace(p, profile=replace(p.profile, name="동명이인", jurisdiction="가상동"))
                   if p.person_id in ids[:2] else replace(p, delivery_settings=(
                       HouseholdDeliverySetting(Meal.DINNER, form="박스"),)) for p in roster.persons)
    enrollments = tuple(replace(e, period=InclusiveDateRange(DAY, None)) for e in roster.enrollments)
    states = roster_entity_states(replace(roster, persons=people, enrollments=enrollments))
    for person_id in ids:
        event = StatusEvent(uuid4(), source.revision_id, person_id, Meal.DINNER, MealStatus.DELIVERY,
                            InclusiveDateRange(DAY), datetime(2028, 2, 1, tzinfo=UTC))
        states[EntityRef("status.event", event.event_id)] = status_event_state(event)
    source = HistoricalSnapshot(source.revision_id, states)
    report, = prepare_happy_report_data(source, DAY, DAY, (Meal.DINNER,), delivery_forms=(None,),
        remark_options=ReportRemarkOptions(include_excluded_deliveries=True)).reports
    note = "\n".join(row.dinner_note for row in report.rows)
    assert report.dinner_total == 2
    assert len(report.rows) == 1
    assert "배송 2/29~" in note and "신규" not in note
    assert note.count("동명이인") == 2
    assert roster.person(ids[-1]).profile.name not in note


def test_unselected_breakfast_status_is_read_on_each_report_date(tmp_path):
    source, (first, _, third) = _snapshot(people=3, meals=(Meal.BREAKFAST, Meal.DINNER))
    roster = roster_from_historical_snapshot(source)
    roster = replace(roster, enrollments=tuple(e for e in roster.enrollments
        if (e.person_id, e.meal) != (third, Meal.BREAKFAST)))
    source = pause(HistoricalSnapshot(source.revision_id, roster_entity_states(roster)), first, Meal.BREAKFAST)
    options = ReportRemarkOptions(columns=("status:breakfast",))
    data = prepare_happy_report_data(source, DAY, DAY + timedelta(days=1), (Meal.DINNER,), remark_options=options)
    output = tmp_path / "status.xlsx"
    make_happy_report_publication(data.reports, output, paths())
    book = load_workbook(output, rich_text=True)
    try:
        assert all(report.breakfast_total == 0 and report.dinner_total == 3 for report in data.reports)
        for tab, status in (("28.02.29", "일시중지"), ("28.03.01", "배송")):
            sheet = book[tab]
            assert [sheet[f"C{r}"].value for r in (4, 5)] == ["수내동", "정자동"]
            assert "I4:I5" in {str(item) for item in sheet.merged_cells.ranges}
            assert str(sheet["I4"].value) == f"배송\n(아동2)\n-\n(아동3)\n{status}\n(아동1)"
            assert sheet["I5"].value is None
    finally:
        book.close()


@pytest.mark.parametrize("meal", (Meal.LUNCH, Meal.DINNER, Meal.BREAKFAST))
def test_no_counted_driver_keeps_only_excluded_form_note(tmp_path, meal):
    source, _ = _snapshot(meals=(meal,), delivery_settings=(HouseholdDeliverySetting(meal, form="박스"),))
    options = ReportRemarkOptions(separate_forms=("박스",))
    data = prepare_happy_report_data(source, DAY, DAY, (meal,), delivery_forms=(None,), remark_options=options)
    assert data.shipments == ()
    report, = data.reports
    assert (report.breakfast_total, report.lunch_total, report.dinner_total) == (0, 0, 0)
    output = tmp_path / "excluded.xlsx"
    make_happy_report_publication(data.reports, output, paths())
    book = load_workbook(output, rich_text=True)
    try:
        sheet = book.active
        assert sheet["B4"].value == "김기사"
        assert str(sheet["I4"].value) == "박스 별도\n(아동1)"
        assert all(sheet.cell(r, c).value is None for r in (4, 5) for c in (4, 5, 6, 7, 8, 10))
    finally:
        book.close()


def test_weekend_breakfast_status_uses_its_actual_delivery_day(tmp_path):
    friday = date(2028, 3, 3)
    saturday = friday + timedelta(days=1)
    source, (person,) = _snapshot(meals=(Meal.BREAKFAST, Meal.DINNER))
    source = pause(source, person, Meal.BREAKFAST, friday)
    options = ReportRemarkOptions(columns=("status:breakfast",))
    result = prepare_happy_report_data(source, saturday, saturday, (Meal.DINNER,), remark_options=options)
    path = tmp_path / "weekend.xlsx"
    make_happy_report_publication(result.reports, path, paths())
    book = load_workbook(path, rich_text=True)
    try:
        assert str(book.active["I4"].value) == "일시중지\n(아동1)"
        assert book.active["E4"].value == 1
    finally:
        book.close()
