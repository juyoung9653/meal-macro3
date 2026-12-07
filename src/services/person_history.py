"""Read-only, user-facing history tables shared by the desktop and exports.

Rows are oldest first.  Timestamps are converted to Korea Standard Time and
made naive because the presentation surfaces label them as KST.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from src.domain.delivery_routing import ROUTING_EVENT_KIND, routing_state_from_snapshot
from src.domain.projections import (
    ASSIGNMENT_KIND,
    CUSTOM_FIELD_KIND,
    ENROLLMENT_KIND,
    PERSON_KIND,
    STATUS_EVENT_KIND,
)
from src.domain.revision_visibility import effective_history_revisions
from src.domain.revisions import (
    HistoricalSnapshot,
    EntityRef,
    RevisionRecord,
    RevisionSource,
    format_revision_timestamp,
)
from src.domain.roster import RosterSnapshot
from .history_values import changed_driver_entries, delivery_setting_changes, lunch_period_changes

_KST = ZoneInfo("Asia/Seoul")
_INFO_HEADINGS = ("기록 시각(KST)", "적용일", "변경번호", "사람 UUID", "성명", "대상", "항목", "이전 값", "변경 값", "사유", "변경자")
_MEAL_HEADINGS = ("기록 시각(KST)", "적용일", "변경번호", "사람 UUID", "성명", "식종", "구분", "이전 값", "변경 값", "접수 채널", "사유", "변경자")
_COMPLAINT_HEADINGS = ("접수 시각(KST)", "기록 시각(KST)", "변경자", "민원 ID", "사람 UUID", "성명", "식종", "채널", "내용")


def is_roster_import_history(record: RevisionRecord) -> bool:
    """Exclude ordinary Excel roster imports from user-facing change histories."""
    if "workspace_branch" in record.metadata.decisions:
        return True
    if record.metadata.source is not RevisionSource.IMPORT or record.import_batch is None:
        return False
    purpose = record.metadata.decisions.get("import_purpose")
    if purpose is not None:
        return purpose == "database"
    # Older import revisions did not record their purpose.
    return record.metadata.reason == "Excel 명단 가져오기"


def build_history_tables(
    roster: RosterSnapshot,
    snapshot: HistoricalSnapshot,
    revisions: tuple[RevisionRecord, ...],
    *,
    person_id: UUID | None = None,
) -> dict[str, tuple[tuple[str, ...], tuple[tuple[object, ...], ...]]]:
    """Build stable tables for the passed immutable revision ancestry only."""
    if person_id is not None and not isinstance(person_id, UUID):
        raise TypeError("person_id는 UUID 또는 None이어야 합니다.")
    from .september30_cleanup import hidden_history_changes
    hidden_meals = hidden_history_changes(revisions) if revisions else set()
    meal_revision_ids = {record.metadata.revision_id for record in effective_history_revisions(revisions)
                         if "snapshot_restore_target" not in record.metadata.decisions}
    revisions = tuple(record for record in revisions if "workspace_branch" not in record.metadata.decisions)
    info: list[tuple[object, ...]] = []
    meals: list[tuple[object, ...]] = []
    historical_names = {}
    custom_labels = {}
    for record in revisions:
        for change in record.changes:
            state = change.after or change.before or {}
            if change.entity_kind == PERSON_KIND and state.get("name"):
                historical_names[change.entity_id] = state["name"]
            elif change.entity_kind == CUSTOM_FIELD_KIND and state.get("name"):
                custom_labels[str(change.entity_id)] = state["name"]
    custom_labels.update({str(item.definition_id): item.name for item in roster.custom_fields})
    drivers = {str(item.driver_id): item.name for item in routing_state_from_snapshot(snapshot).drivers}
    profiles: dict[UUID, Mapping] = {}
    routing_events: dict[UUID, Mapping] = {}
    for record in sorted(revisions, key=lambda item: item.metadata.recorded_at):
        if is_roster_import_history(record):
            _remember_routing_history(record, profiles, routing_events)
            continue
        metadata = record.metadata
        stamp = _kst(metadata.recorded_at)
        code = format_revision_timestamp(metadata.recorded_at)
        for change in record.changes:
            before, after = change.before or {}, change.after or {}
            if (metadata.revision_id, EntityRef(change.entity_kind, change.entity_id)) in hidden_meals:
                continue
            target = _person_id(change.entity_kind, change.entity_id, before, after)
            if person_id is not None and target != person_id:
                continue
            if target is None and person_id is not None:
                continue
            applied = metadata.effective_on
            intake = _intake_channel(metadata.decisions)
            name = _person_name(roster, target, before, after) or historical_names.get(target, "")
            if change.entity_kind == PERSON_KIND:
                for field, old, new in _differences(before, after):
                    if field == "delivery_settings":
                        for _, label, old_text, new_text in delivery_setting_changes(
                            change.before, change.after, person=True,
                        ):
                            info.append((stamp, applied, code, str(target), name, "개인정보", label, old_text, new_text, metadata.reason, metadata.actor.username))
                        continue
                    if field == "custom_values":
                        for custom_field, custom_old, custom_new in _differences(
                            _mapping(old), _mapping(new)
                        ):
                            label = custom_labels.get(custom_field, custom_field)
                            info.append((stamp, applied, code, str(target), name, "개인정보", f"사용자 정의: {label}", _custom_value_text(custom_old), _custom_value_text(custom_new), metadata.reason, metadata.actor.username))
                        continue
                    if field == "lunch_period":
                        values = lunch_period_changes(before, after, dated_only=person_id is not None)
                        if values is None:
                            continue
                        old_text, new_text = values
                    else:
                        old_text, new_text = _text(old), _text(new)
                    info.append((stamp, applied, code, str(target), name, "개인정보", _label(field), old_text, new_text, metadata.reason, metadata.actor.username))
            elif change.entity_kind == ROUTING_EVENT_KIND and target is not None:
                for field, old, new in _differences(before, after):
                    if field in {"person_id", "position", "effective_on"}:
                        continue
                    target_rows = meals if field == "driver_ids" else info
                    if target_rows is meals:
                        if metadata.revision_id not in meal_revision_ids:
                            continue
                        old, new = changed_driver_entries(old, new)
                        target_rows.append((stamp, applied, code, str(target), name, "식종별", "배송담당", _driver_text(old, drivers), _driver_text(new, drivers), intake, metadata.reason, metadata.actor.username))
                    else:
                        if field == "jurisdiction" and change.before is None:
                            old = _jurisdiction_before(after, profiles, routing_events)
                        target_rows.append((stamp, applied, code, str(target), name, "배송·주소", f"{_label(field)} 등록" if not before else _label(field), _text(old), _text(new), metadata.reason, metadata.actor.username))
            elif change.entity_kind == STATUS_EVENT_KIND:
                if metadata.revision_id not in meal_revision_ids:
                    continue
                meal = after.get("meal", before.get("meal", "공통"))
                meals.append((
                    stamp,
                    applied,
                    code,
                    str(target),
                    name,
                    _text(meal),
                    "상태 변경",
                    _status_event_text(before) if change.before is not None else "",
                    _status_event_text(after) if change.after is not None else "",
                    intake,
                    metadata.reason,
                    metadata.actor.username,
                ))
            elif change.entity_kind in {ENROLLMENT_KIND, ASSIGNMENT_KIND}:
                if metadata.revision_id not in meal_revision_ids:
                    continue
                meal = after.get("meal", before.get("meal", "공통"))
                category = {ENROLLMENT_KIND: "가입기간", ASSIGNMENT_KIND: "배송배정"}[change.entity_kind]
                diffs = _differences(before, after)
                if not diffs:
                    diffs = (("기록", before, after),)
                for field, old, new in diffs:
                    if field in {"person_id", "revision_id", "recorded_at", "meal"}:
                        continue
                    old_text = _meal_text(field, old) if field == "기록" or field in before else ""
                    new_text = _meal_text(field, new) if field == "기록" or field in after else ""
                    meals.append((stamp, applied, code, str(target), name, _text(meal), f"{category}: {_label(field)}", old_text, new_text, intake, metadata.reason, metadata.actor.username))
        _remember_routing_history(record, profiles, routing_events)

    complaints = _complaint_rows(roster, snapshot, revisions, person_id, historical_names)
    return {
        "정보 변경": (_INFO_HEADINGS, tuple(info)),
        "식종 변경": (_MEAL_HEADINGS, tuple(meals)),
        "민원": (_COMPLAINT_HEADINGS, tuple(complaints)),
    }


def _remember_routing_history(record, profiles, routing_events):
    for change in record.changes:
        if change.entity_kind not in {PERSON_KIND, ROUTING_EVENT_KIND}:
            continue
        target = profiles if change.entity_kind == PERSON_KIND else routing_events
        if change.after is None:
            target.pop(change.entity_id, None)
        else:
            target[change.entity_id] = change.after


def _jurisdiction_before(event, profiles, routing_events):
    """An inserted event inherits the jurisdiction already effective that day."""
    person_id = UUID(event["person_id"])
    value = profiles.get(person_id, {}).get("jurisdiction")
    prior = sorted(
        (state for state in routing_events.values()
         if state.get("person_id") == str(person_id)
         and state.get("jurisdiction") is not None
         and state["effective_on"] <= event["effective_on"]),
        key=lambda state: (state["effective_on"], state["position"]),
    )
    for state in prior:
        value = state["jurisdiction"]
    return value


def _complaint_rows(roster: RosterSnapshot, snapshot: HistoricalSnapshot, revisions: tuple[RevisionRecord, ...], person_id: UUID | None, historical_names: Mapping) -> list[tuple[object, ...]]:
    from src.domain.complaints import complaints_from_snapshot
    records = {change.entity_id: record.metadata for record in revisions for change in record.changes if change.entity_kind == "complaint"}
    rows = []
    for item in complaints_from_snapshot(snapshot):
        if person_id is not None and item.person_id != person_id:
            continue
        record = records.get(item.complaint_id)
        name = _person_name(roster, item.person_id, {}, {}) or historical_names.get(item.person_id, "")
        rows.append((_kst(item.received_at), "" if record is None else _kst(record.recorded_at), "" if record is None else record.actor.username, str(item.complaint_id), str(item.person_id), name, ", ".join(meal.value for meal in item.meals), item.channel.value, item.content))
    return sorted(rows, key=lambda row: row[0])


def _person_id(kind: str, entity_id: UUID, before: Mapping, after: Mapping) -> UUID | None:
    if kind == PERSON_KIND:
        return entity_id
    value = after.get("person_id", before.get("person_id"))
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _differences(before: Mapping, after: Mapping):
    keys = sorted(set(before) | set(after))
    return tuple((key, before.get(key), after.get(key)) for key in keys if before.get(key) != after.get(key))


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _kst(value: datetime) -> datetime:
    return value.astimezone(_KST).replace(tzinfo=None) if value.tzinfo else value.replace(tzinfo=None)


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, Mapping):
        return " · ".join(f"{_label(str(key))}: {_text(item) or '미지정'}" for key, item in value.items()) or "없음"
    if isinstance(value, (tuple, list)):
        return "; ".join(_text(item) for item in value)
    return str(value)


def _custom_value_text(value: object) -> str:
    if isinstance(value, Mapping) and value.get("kind") in {"scalar", "date"}:
        return _text(value.get("value"))
    return _text(value)


def _meal_text(field: str, value: object) -> str:
    """Present projected meal state without leaking its serialized field syntax."""
    if field == "ends_on" and value is None:
        return "종료일 미지정"
    if field == "starts_on" and value is None:
        return "시작일 미지정"
    if field == "periods" and isinstance(value, (tuple, list)):
        return " · ".join(_period_text(item) for item in value)
    if isinstance(value, Mapping):
        return " · ".join(
            f"{_label(str(key))}: {('미지정' if item is None else _meal_text(str(key), item)) or '미지정'}"
            for key, item in value.items()
            if key not in {"person_id", "revision_id", "recorded_at", "meal"}
        )
    if isinstance(value, (tuple, list)):
        return " · ".join(_meal_text(field, item) for item in value)
    return _text(value)


def _period_text(value: object) -> str:
    if not isinstance(value, Mapping) or not {"starts_on", "ends_on"} <= value.keys():
        return _meal_text("", value)
    start, end = value["starts_on"], value["ends_on"]
    if start and end:
        return f"{start} ~ {end}"
    if start:
        return f"{start}부터 · 종료일 미지정"
    if end:
        return f"시작일 미지정 · {end}까지"
    return "시작일·종료일 미지정"


def _status_event_text(state: Mapping) -> str:
    """Render one status event as one readable, atomic history value."""
    parts = []
    if "status" in state:
        parts.append(f"상태: {_text(state.get('status')) or '미지정'}")
    if "starts_on" in state or "ends_on" in state:
        parts.append(
            "기간: "
            + _period_text(
                {
                    "starts_on": state.get("starts_on"),
                    "ends_on": state.get("ends_on"),
                }
            )
        )
    source_text = state.get("source_text")
    if "source_text" in state and not _is_generated_status_source(state, source_text):
        parts.append(f"사유: {_text(source_text) or '미지정'}")
    if parts:
        return "\n".join(parts)
    return _meal_text("기록", state)


def _is_generated_status_source(state: Mapping, source_text: object) -> bool:
    if not isinstance(source_text, str):
        return False
    meal = state.get("meal")
    status = state.get("status")
    if not isinstance(meal, str) or not isinstance(status, str):
        return False
    starts = state.get("starts_on") or "이전부터"
    ends = state.get("ends_on") or "계속"
    return source_text == f"{meal} {status} · {starts} ~ {ends}"


def _driver_text(value: object, names: Mapping[str, str]) -> str:
    if value is None:
        return "기록 없음"
    if isinstance(value, Mapping):
        return " · ".join(
            f"{meal}: {names.get(str(driver_id), '이름을 확인할 수 없는 항목') if driver_id else '미지정'}"
            for meal, driver_id in value.items()
        ) or "없음"
    return _text(value)


def _label(value: str) -> str:
    return {
        "name": "성명", "birth_date": "생년월일", "school_type": "취학유형",
        "lunch_period": "중식 기간",
        "school_name": "학교명", "grade": "학년", "class_name": "반",
        "household_head_name": "세대주 성명", "relationship_to_child": "아동과의 관계",
        "jurisdiction": "관할동", "provider": "제공기관", "telephone": "전화번호",
        "mobile_phone": "핸드폰", "note": "비고",
        "road_address": "도로명주소", "detail_address": "상세주소", "driver_ids": "배송담당",
        "periods": "기간", "starts_on": "시작일", "ends_on": "종료일", "source_text": "사유",
        "status": "상태", "sequence": "배송순서", "driver": "배송담당",
    }.get(value, _history_field_label(value))


def _history_field_label(value):
    from .revision_history import _field_label
    return _field_label(value)


def _person_name(roster: RosterSnapshot, person_id: UUID | None, before: Mapping, after: Mapping) -> str:
    if person_id is not None:
        try:
            return roster.person(person_id).profile.name
        except KeyError:
            pass
    for state in (after, before):
        name = state.get("name") if isinstance(state, Mapping) else None
        if isinstance(name, str):
            return name
    return ""


def meal_change_details(decisions: Mapping) -> tuple[str, str]:
    """Read optional user-entered details without treating generated reasons as notes."""
    note = ""
    for key in ("meal_status_change", "batch_meal_status_change"):
        choice = decisions.get(key)
        if isinstance(choice, Mapping) and isinstance(choice.get("note"), str):
            note = choice["note"].strip()
            break
    return _intake_channel(decisions).strip() or "-", note


def _intake_channel(decisions: Mapping) -> str:
    for key in ("meal_status_change", "batch_meal_status_change", "roster_row_change"):
        choice = decisions.get(key)
        if isinstance(choice, Mapping):
            value = choice.get("intake_channel")
            if isinstance(value, str):
                return value
    return ""
