"""Happy lunchbox route totals from the current SQLite delivery contract."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from types import SimpleNamespace

from src.domain.daily_report_choices import ReportRemarkOptions
from src.domain.daily_driver_order import daily_driver_orders
from src.domain.pause_conversion import pause_conversion_from_snapshot
from src.domain.projections import status_events_from_historical_snapshot
from src.domain.roster import Meal
from src.domain.status import resolve_status_history
from src.services.daily_report_mapping import DailyReportMapping
from src.services.happy_delivery_presence import happy_recipient_presences
from src.services.happy_report_history import HappyReportHistory
from src.services.delivery_households import require_delivery_household
from src.services.delivery_report_remarks import address_remark_columns, build_additional_remarks, report_remark_columns
from src.services.sqlite_delivery_report_service import delivery_forms_from_snapshot


@dataclass(frozen=True)
class DeliveryRoute:
    driver: str
    region: str


@dataclass
class DailyDeliveryRow:
    route: DeliveryRoute
    breakfast: int = 0
    dinner: int = 0
    lunch: int = 0
    dinner_packages: str = ""
    note: str = ""
    dinner_note: str | None = None
    breakfast_note: str | None = None
    lunch_note: str | None = None
    dinner_order: int = 0
    lunch_order: int = 0
    _dinner_household_keys: list[str] = field(default_factory=list, repr=False)
    _lunch_household_keys: list[str] = field(default_factory=list, repr=False)
    note_headings: tuple[str, ...] = ()


@dataclass(frozen=True)
class DailyDeliverySheet:
    delivery_date: date
    rows: tuple[DailyDeliveryRow, ...]
    breakfast_total: int
    dinner_total: int
    lunch_total: int
    show_term: bool = False
    breakfast_on: date | None = None
    dinner_on: date | None = None
    lunch_on: date | None = None
    show_lunch: bool = False


@dataclass(frozen=True)
class PreparedHappyReports:
    reports: tuple[DailyDeliverySheet, ...]
    shipments: tuple
    calculation_manifest: dict


def prepare_happy_report_data(snapshot, period_start, period_end, meals, *,
                              mapping_snapshot=None, delivery_forms=None,
                              remark_options=ReportRemarkOptions(), revisions=None):
    if type(period_start) is not date or type(period_end) is not date or period_start > period_end:
        raise ValueError("일일식수의 시작일과 종료일을 확인해주세요.")
    meals = tuple(meals)
    if not meals or any(not isinstance(meal, Meal) for meal in meals) or len(set(meals)) != len(meals):
        raise ValueError("일일식수에 포함할 식종을 중복 없이 선택해주세요.")
    mapping_snapshot = snapshot if mapping_snapshot is None else mapping_snapshot
    report_mapping = DailyReportMapping(snapshot, mapping_snapshot, "행복도시락")
    roster = report_mapping.roster
    routing = report_mapping.routing
    if not isinstance(remark_options, ReportRemarkOptions) or set(remark_options.columns) - {
        key for key, _ in report_remark_columns(roster)
    }:
        raise ValueError("일일식수 비고 항목을 확인해주세요.")
    allowed = None if delivery_forms is None else set(delivery_forms)
    if allowed is not None and (not allowed or allowed - set(delivery_forms_from_snapshot(snapshot))):
        raise ValueError("일일식수 배송 형태를 확인해주세요.")
    sample_start = period_start - timedelta(days=28)
    remark_shipments = happy_recipient_presences(snapshot, roster, sample_start, period_end, meals, include_paused=False)

    def form_for(person_id, day, meal):
        return next((item.form for item in roster.delivery_settings_for(person_id, on=day)
                     if item.meal is meal), None)

    def route_for(person_id, day, meal):
        values = report_mapping.values_for(person_id, day, meal)
        return DeliveryRoute(values["driver"], values["region"])

    def presence_for(person_id, route, meal, form):
        return SimpleNamespace(person_id=person_id, driver=route.driver, form=form,
            sequence=roster.resolve_assignment(person_id, meal).sequence or "")

    shipments = []
    rows_by_day = defaultdict(dict)
    form_shipments = defaultdict(list)
    presences = defaultdict(list)
    for shipment in remark_shipments:
        day, meal = shipment.delivery_on, shipment.meal
        if day < period_start:
            continue
        form = form_for(shipment.person_id, shipment.service_dates[0], meal)
        included = allowed is None or form in allowed
        show_form = form in remark_options.separate_forms and (included or remark_options.include_excluded_deliveries)
        if not included and not show_form:
            continue
        if show_form:
            form_shipments[day, meal].append(shipment)
        if not included:
            continue
        shipments.append(shipment)
        route = route_for(shipment.person_id, day, meal)
        row = rows_by_day[day].setdefault(route, DailyDeliveryRow(route))
        field_name = meal.name.lower()
        setattr(row, field_name, getattr(row, field_name) + 1)
        household_id = require_delivery_household(roster, shipment.person_id, shipment.service_dates)
        if shipment.meal in (Meal.DINNER, Meal.LUNCH):
            keys = row._lunch_household_keys if shipment.meal is Meal.LUNCH else row._dinner_household_keys
            keys.append(str(household_id))
        presences[day, meal].append(presence_for(shipment.person_id, route, meal, form))
    events = defaultdict(list)
    for event in status_events_from_historical_snapshot(snapshot):
        events[event.person_id, event.meal].append(event)
    conversion = pause_conversion_from_snapshot(snapshot)
    histories = {(person.person_id, meal): resolve_status_history(person.person_id, meal,
        tuple(events[person.person_id, meal]), same_month_pause=conversion.same_month)
        for person in roster.persons for meal in Meal}
    automatic_history = HappyReportHistory(snapshot, roster, histories, remark_shipments, revisions)
    address_columns = set(remark_options.columns) & address_remark_columns(
        roster, (report_mapping.mapping["address"], report_mapping.fallbacks.get("address")))
    remark_keys = dict.fromkeys((*presences, *form_shipments))
    if address_columns:
        for offset in range((period_end - period_start).days + 1):
            day = period_start + timedelta(days=offset)
            for meal in meals:
                remark_keys.setdefault((day, meal))
    shown_addresses = defaultdict(set)
    address_note_routes = set()
    for day, meal in remark_keys:
        selected = presences.get((day, meal), ())
        separate = form_shipments.get((day, meal), ())
        actions = automatic_history.actions_for(day, meal, allowed)

        def group_for(person_id):
            return route_for(person_id, day, meal)

        candidates = selected
        include_value = None
        address_people = set()
        if address_columns:
            delivered = {item.person_id for item in selected}
            candidates = (*selected, *(presence_for(person_id, group_for(person_id), meal,
                                                     form_for(person_id, day, meal))
                                       for person_id in actions if person_id not in delivered))
            sheet_addresses = shown_addresses[day, meal is Meal.LUNCH]

            def include_value(person_id, route, key, value):
                if key not in address_columns:
                    return person_id in delivered
                if person_id not in actions:
                    return False
                address_people.add(person_id)
                identity = route, person_id, value
                if identity in sheet_addresses:
                    return False
                sheet_addresses.add(identity)
                address_note_routes.add((day, meal, route))
                return True

        additional, headings = build_additional_remarks(roster, report_mapping.for_meal(meal), histories, day, meal,
            candidates, remark_options, form_shipments=separate, include_headings=True,
            group_for=group_for, include_value=include_value)
        if not selected and not separate:
            actions = {person_id: action for person_id, action in actions.items() if person_id in address_people}
        status = report_mapping.remarks_for(histories, day, meal, remark_shipments, allowed, selected,
                                           actions=actions, group_for=group_for)
        for route in dict.fromkeys((*additional, *status)):
            row = rows_by_day[day].setdefault(route, DailyDeliveryRow(route))
            parts = (status.get(route, ""), additional.get(route, ""))
            if remark_options.position == "above":
                parts = reversed(parts)
            setattr(row, meal.name.lower() + "_note", "\n".join(part for part in parts if part))
            row.note_headings = tuple(dict.fromkeys((*row.note_headings, *headings.get(route, ()))))
    ranks = {driver.name: index for index, driver in enumerate(routing.drivers)}
    if routing.driver_order is not None:
        by_id = {driver.driver_id: driver for driver in routing.drivers}
        ranks = {by_id[driver_id].name: index for index, driver_id in enumerate(routing.driver_order)}
    drivers = {driver.driver_id: driver.name for driver in routing.drivers}
    meal_ranks = {meal: {drivers[driver_id]: index for index, driver_id in enumerate(order)}
                  for meal, order in daily_driver_orders(snapshot, routing).items()}
    references = {(item.delivery_on, item.meal): item.delivery_on for item in shipments}
    display_reports = []
    show_term = any(enrollment.meal in meals and enrollment.meal in (Meal.BREAKFAST, Meal.DINNER)
                    for enrollment in roster.enrollments)
    show_lunch = Meal.LUNCH in meals and any(
        enrollment.meal is Meal.LUNCH for enrollment in roster.enrollments
    )
    day = period_start
    while day <= period_end:
        rows = tuple(sorted(rows_by_day.get(day, {}).values(),
            key=lambda row: (ranks.get(row.route.driver, len(ranks)), row.route.driver, row.route.region)))
        term_meal = Meal.DINNER if any(row.dinner or row.dinner_note for row in rows) else Meal.BREAKFAST
        for row in rows:
            row.dinner_order = meal_ranks[term_meal].get(row.route.driver, len(drivers))
            row.lunch_order = meal_ranks[Meal.LUNCH].get(row.route.driver, len(drivers))
            row.dinner_packages = "/".join(f"{size}*{count}" for size, count in
                sorted(Counter(Counter(row._dinner_household_keys).values()).items(), reverse=True))
            # The term sheet has one shared note column for breakfast and dinner.
            term_notes = {}
            for meal in meals:
                if meal is Meal.LUNCH:
                    continue
                note = getattr(row, meal.name.lower() + "_note")
                if note:
                    # Matching address text can come from different people.
                    address_meal = meal if (day, meal, row.route) in address_note_routes else None
                    term_notes[note, address_meal] = note
            row.dinner_note = "\n".join(term_notes.values())
        if show_term or show_lunch:
            display_reports.append(DailyDeliverySheet(day, rows, sum(row.breakfast for row in rows),
                sum(row.dinner for row in rows), sum(row.lunch for row in rows), show_term,
                breakfast_on=references.get((day, Meal.BREAKFAST)),
                dinner_on=references.get((day, Meal.DINNER)),
                lunch_on=references.get((day, Meal.LUNCH)), show_lunch=show_lunch))
        day += timedelta(days=1)
    manifest = {"happy_report_contract_version": 8,
        "source_revision_id": str(snapshot.revision_id),
        "recipient_basis": "enrolled_delivery",
        "display_reference_days": [{"date": report.delivery_date.isoformat(),
            "breakfast": report.breakfast_on.isoformat() if report.breakfast_on else None,
            "dinner": report.dinner_on.isoformat() if report.dinner_on else None,
            "lunch": report.lunch_on.isoformat() if report.lunch_on else None} for report in display_reports],
        "report_period_start": period_start.isoformat(), "report_period_end": period_end.isoformat(),
        "selected_delivery_forms": None if allowed is None else list(delivery_forms),
        "remarks": remark_options.manifest(),
        "column_mapping": report_mapping.manifest(),
        "household_grouping": "database_household", "quantity_basis": "one_per_enrolled_recipient",
        "breakfast_quantity_basis": "one_per_enrolled_recipient"}
    return PreparedHappyReports(tuple(display_reports), tuple(shipments), manifest)
