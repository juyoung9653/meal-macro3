"""Visible meal actions for the happiness daily report, not delivery facts."""

from datetime import date, timedelta

from src.domain.meal_history_cancellation import CANCELLATION_KIND, MealHistoryTarget
from src.domain.roster import Meal
from src.domain.status import MealStatus, weekday_suffix
from src.services.delivery_report_remarks import _month_day, remark_sample_dates
from src.services.monthly_meal_history import visible_meal_history_action_ids


class HappyReportHistory:
    def __init__(self, snapshot, roster, histories, shipments, revisions):
        self.roster, self.histories = roster, histories
        self.active_dates = {}
        for shipment in shipments:
            self.active_dates.setdefault(shipment.meal, set()).add(shipment.delivery_on)
        if revisions is not None:
            self.events, self.starts = visible_meal_history_action_ids(snapshot, tuple(revisions))
        else:
            # Snapshot-only callers still have explicit status entities, but
            # no audit evidence that a bare enrollment was a manual row add.
            cancelled = {MealHistoryTarget.from_state(state).entity_id
                         for ref, state in snapshot.entities.items() if ref.entity_kind == CANCELLATION_KIND}
            self.events = {event.event_id for history in histories.values() for event in history.events
                           if event.event_id not in cancelled}
            self.starts = set()

    def actions_for(self, day, meal, allowed_forms):
        samples = set(remark_sample_dates(day, meal, self.active_dates.get(meal, set())))
        # A late stop/pause should not depend on somebody having shipped on
        # its effective day. Keep the prior weekday and breakfast's narrower window.
        samples.update(day - timedelta(days=offset) for offset in range(
            1 if meal is Meal.BREAKFAST else day.weekday() + 1))
        samples = sorted(samples)
        actions = {}
        for person in self.roster.persons:
            person_id = person.person_id
            if allowed_forms is not None:
                form = next((setting.form for setting in self.roster.delivery_settings_for(person_id, on=day)
                             if setting.meal is meal), None)
                if form not in allowed_forms:
                    continue
            history = self.histories[person_id, meal]
            action, pause = "", None
            for sampled_on in samples:
                enrolled = meal in self.roster.meals_for(person_id, on=sampled_on)
                interval = next((item for item in history.intervals if item.contains(sampled_on)), None)
                winner = _winning_event(history, sampled_on)
                active = self._action(history, sampled_on, interval, winner) if enrolled else ""
                if active:
                    action = active
                    pause = (sampled_on, interval.period.ends_on) if active.startswith("일시중지 ") else None
                elif pause is not None:
                    paused_on, pause_end = pause
                    delivered = enrolled and (interval is None or interval.status is MealStatus.DELIVERY)
                    hidden_restart = (winner is not None and winner.event_id not in self.events
                                      and winner.period.starts_on is not None and winner.period.starts_on > paused_on)
                    action = "복원" if delivered and sampled_on > pause_end and not hidden_restart else ""
                    if sampled_on > pause_end or hidden_restart:
                        pause = None
            if action:
                actions[person_id] = action
        return actions

    def _action(self, history, day, interval, winner):
        if winner is not None and winner.event_id in self.events and interval is not None:
            start, end = interval.period.starts_on, interval.period.ends_on
            if interval.status is MealStatus.PAUSED:
                # A same-month conversion must not reveal a hidden restart.
                if winner.status is MealStatus.STOPPED:
                    restart = _winning_event(history, end + timedelta(days=1)) if end < date.max else None
                    if restart is None or restart.event_id not in self.events:
                        return f"중지 {_month_day(winner.period.starts_on)}~" if _starts_on(winner, day) else ""
                period = _month_day(start)
                if start != end:
                    period += f"~{_month_day(end)}"
                return f"일시중지 {period}{weekday_suffix(interval.weekdays)}"
            if _starts_on(winner, day):
                return f"{winner.status.value} {_month_day(winner.period.starts_on)}~"
        if ((interval is None or interval.status is MealStatus.DELIVERY)
                and (history.person_id, history.meal, day) in self.starts):
            return f"신규 {_month_day(day)}~"
        return ""


def _winning_event(history, day):
    # Match the status resolver's later-recorded-wins rule, including ties.
    return max((event for event in reversed(history.events) if event.period.contains(day)
                and day.weekday() in event.weekdays), key=lambda event: event.recorded_at, default=None)


def _starts_on(event, day):
    start = event.period.starts_on
    return start is not None and (day - start).days == min(
        (weekday - start.weekday()) % 7 for weekday in event.weekdays)
