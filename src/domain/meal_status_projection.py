"""One eligibility rule for the roster, route editor and persisted route numbers."""
from .delivery_dates import physical_delivery_on
from .roster import Meal
from .school_calendar import SchoolLunchScheduleMissingError
from .status import MealStatus


def effective_meal_status(roster, histories, calendar, person_id, meal, day, *, enrolled_meals=None):
    """Resolve display eligibility without applying recurring delivery weekdays."""
    meals = roster.meals_for(person_id, on=day) if enrolled_meals is None else enrolled_meals
    if meal not in meals:
        return None
    if meal is Meal.LUNCH:
        try:
            if not calendar.vendor_service_available(roster.person(person_id).profile, day):
                return None
        except SchoolLunchScheduleMissingError:
            return None
    history = histories.get((person_id, meal))
    return delivery_status_on(roster, history, person_id, meal, day)


def delivery_status_on(roster, history, person_id, meal, day):
    interval = delivery_interval_on(roster, history, person_id, meal, day)
    return interval.status if interval else MealStatus.DELIVERY


def delivery_interval_on(roster, history, person_id, meal, day):
    if history is None or not history.events:
        return None
    interval = next((item for item in history.intervals if item.contains(day)), None)
    if meal is Meal.BREAKFAST and (interval is None or interval.status is MealStatus.DELIVERY):
        delivery_day = physical_delivery_on(roster, roster.person(person_id), meal, day)
        if delivery_day != day:
            bundled = next((item for item in history.intervals if item.contains(delivery_day)), None)
            if bundled is not None and bundled.status is not MealStatus.DELIVERY:
                return bundled
    return interval
