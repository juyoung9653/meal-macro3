"""Shared presentation for structured, recorded history values."""

from collections.abc import Mapping

from src.domain.delivery_defaults import delivery_defaults_from_state, delivery_defaults_state


_WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")
_MEAL_ORDER = ("석식", "조식", "중식")
_DELIVERY_FIELDS = (
    ("form", "제공 형태", "별도 지정 없음"),
    ("weekdays", "제공 요일", "기본 요일 사용"),
    ("delivery_weekdays", "배송 요일", "기본 배송 요일 사용"),
)


def delivery_setting_changes(before, after, *, person=False, defaults=False):
    """Return (field identity, label, old text, new text) for stored changes.

    A missing person override delegates the whole setting to the household.
    An explicit empty override skips it and uses the operating defaults. Do not
    resolve either side's effective values from a snapshot of another date.
    """
    field = "meals" if defaults else "delivery_settings"
    if defaults:
        # No default-setting record means the domain's built-in defaults apply.
        standard = delivery_defaults_state(delivery_defaults_from_state(None))
        before = standard if before is None else before
        after = standard if after is None else after
    old_state, new_state = before, after
    old_meals = _settings_by_meal(old_state, field)
    new_meals = _settings_by_meal(new_state, field)
    rows = []
    for meal in sorted(old_meals.keys() | new_meals.keys(), key=_meal_order):
        for component, label, unset in _DELIVERY_FIELDS:
            old = old_meals.get(meal, {}).get(component)
            new = new_meals.get(meal, {}).get(component)
            if component != "form":
                old = None if old is None else tuple(old)
                new = None if new is None else tuple(new)
            if old == new:
                continue
            days = range(len(_WEEKDAYS))
            if (component == "delivery_weekdays" and old is not None and new is not None
                    and len(old) == len(new) == len(_WEEKDAYS)):
                days = tuple(day for day in days if old[day] != new[day])
            rows.append((
                f"{field}:{meal}:{component}", f"{meal} {label}",
                _delivery_value(component, old, days, unset, old_state, person),
                _delivery_value(component, new, days, unset, new_state, person),
            ))
    if person and not rows:
        old_scope, new_scope = (_override_scope(state) for state in (old_state, new_state))
        if old_scope != new_scope and (field in (old_state or {}) or field in (new_state or {})):
            rows.append((field, "식종별 배송 설정", old_scope, new_scope))
    return tuple(rows)


def _settings_by_meal(state, field):
    return {item["meal"]: item for item in ((state or {}).get(field) or ())}


def _meal_order(meal):
    return (_MEAL_ORDER.index(meal) if meal in _MEAL_ORDER else len(_MEAL_ORDER), meal)


def _override_scope(state):
    if state is None:
        return "개인 기록 없음"
    if "delivery_settings" not in state:
        return "가구 설정 사용"
    return "별도 지정 없음 (기본 설정 사용)"


def _delivery_value(component, value, days, unset, state, person):
    if value is None:
        if person and (state is None or "delivery_settings" not in state):
            scope = _override_scope(state)
            return f"{unset} ({scope})" if component == "form" and state is not None else scope
        return unset
    if component == "weekdays":
        return _day_names(value)
    if component == "delivery_weekdays":
        return _delivery_mapping_text(value, days)
    return str(value)


def _day_names(days):
    return "·".join(_day_name(day) for day in days) or "없음"


def _day_name(day):
    return _WEEKDAYS[day] if type(day) is int and 0 <= day < len(_WEEKDAYS) else "요일 확인 필요"


def _delivery_mapping_text(mapping, days):
    if len(mapping) != len(_WEEKDAYS):
        return "배송 요일 설정 확인 필요"
    groups = {}
    for day in days:
        delivery = mapping[day]
        groups.setdefault(None if delivery == day else delivery, []).append(day)
    return " / ".join(
        f"{_day_names(service)} 제공 → {'당일' if delivery is None else _day_name(delivery)} 배송"
        for delivery, service in groups.items()
    )


def changed_driver_entries(old, new):
    """Keep the routing row grouped, but omit driver entries that did not change."""
    if isinstance(old, Mapping) and isinstance(new, Mapping):
        unchanged = {meal for meal in old.keys() & new.keys() if old[meal] == new[meal]}
        return tuple({meal: driver for meal, driver in value.items() if meal not in unchanged}
                     for value in (old, new))
    return old, new


def period_text(start, end):
    if start and end:
        return f"{start} ~ {end}"
    if start:
        return f"{start}부터 · 종료일 없음"
    if end:
        return f"시작일 없음 · {end}까지"
    return "시작일·종료일 없음"


def lunch_period_changes(before: Mapping, after: Mapping, *, dated_only=False):
    """Distinguish no stored personal period from an explicit registration clear."""
    def display(state):
        if "lunch_period" not in state:
            return False, "개인 중식 기간 미설정"
        period = state["lunch_period"] or {}
        start, end = period.get("starts_on"), period.get("ends_on")
        if not (start or end):
            return False, "중식 등록 해제"
        return True, period_text(start, end)

    old_dated, old_text = display(before)
    new_dated, new_text = display(after)
    if old_text == new_text or (dated_only and not (old_dated or new_dated)):
        return None
    return old_text, new_text
