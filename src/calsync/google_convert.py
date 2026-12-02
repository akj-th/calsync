"""구글 캘린더 이벤트(JSON) ↔ 공통 모델 변환."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Iterable

from icalendar import Event as VEvent

from .ics_convert import recurrence_from_component
from .ids import LINK_PROPERTY
from .model import (
    ConversionError,
    Core,
    Event,
    Override,
    When,
    clean_text,
    is_timed,
    make_event,
    when_key,
)
from .timeutil import DEFAULT_TZ, as_utc, format_local, localize, require_zone

# 생일·부재중 같은 특수 일정은 일반 일정과 구조가 달라 동기화하지 않습니다.
_SUPPORTED_TYPES = {"default"}


# ---------------------------------------------------------------- 읽기


def _read_time(node: dict | None, default_tz: str) -> tuple[When, str | None]:
    if not node:
        raise ConversionError("시작/종료 정보가 없습니다")
    try:
        if node.get("date"):
            return date.fromisoformat(node["date"]), None
        if node.get("dateTime"):
            moment = datetime.fromisoformat(node["dateTime"])
            return localize(moment, node.get("timeZone"), default_tz)
    except ValueError as exc:
        raise ConversionError("시작/종료 값을 해석할 수 없습니다") from exc
    raise ConversionError("시작/종료 정보가 없습니다")


def _core_from_item(item: dict, default_tz: str) -> Core:
    start, tzid = _read_time(item.get("start"), default_tz)
    end, _ = _read_time(item.get("end") or item.get("start"), default_tz)
    if is_timed(start) != is_timed(end):
        raise ConversionError("시작과 종료의 형식(종일/시간)이 서로 다릅니다")
    if is_timed(end):
        end = end.astimezone(start.tzinfo)
    elif end <= start:
        end = start + timedelta(days=1)
    return Core(
        summary=clean_text(item.get("summary")),
        start=start,
        end=end,
        tzid=tzid,
        description=clean_text(item.get("description")),
        location=clean_text(item.get("location")),
    )


def _align(value: When, start: When) -> When:
    """회차 시각을 일정 본체와 같은 형식(종일/시간, 같은 시간대)으로 맞춥니다."""
    if is_timed(start):
        if not is_timed(value):
            return start.replace(year=value.year, month=value.month, day=value.day)
        return value.astimezone(start.tzinfo)
    return value.date() if is_timed(value) else value


def exception_start(item: dict, core: Core, default_tz: str = DEFAULT_TZ) -> When:
    """따로 고치거나 지운 회차가 '원래' 시작하던 시각."""
    raw, _ = _read_time(item.get("originalStartTime"), default_tz)
    return _align(raw, core.start)


def google_to_event(
    master: dict, exceptions: Iterable[dict] = (), *, default_tz: str = DEFAULT_TZ
) -> Event:
    """구글 이벤트를 공통 모델로 바꿉니다.

    `exceptions` 는 이 반복 일정에서 따로 고치거나 지운 회차들입니다
    (`recurringEventId` 가 이 이벤트의 id 인 항목).
    """
    event_type = master.get("eventType", "default")
    if event_type not in _SUPPORTED_TYPES:
        raise ConversionError(f"지원하지 않는 일정 종류입니다: {event_type}")
    if master.get("recurringEventId"):
        raise ConversionError("반복 일정의 개별 회차는 원본과 함께 변환해야 합니다")

    core = _core_from_item(master, default_tz)

    lines = [str(line).strip() for line in master.get("recurrence") or [] if str(line).strip()]
    rrules: list[str] = []
    exdates: list[When] = []
    rdates: list[When] = []
    if lines:
        text = "BEGIN:VEVENT\r\n" + "\r\n".join(lines) + "\r\nEND:VEVENT\r\n"
        try:
            fragment = VEvent.from_ical(text)
        except Exception as exc:  # noqa: BLE001
            raise ConversionError("반복 규칙을 해석할 수 없습니다") from exc
        rrules, exdates, rdates = recurrence_from_component(fragment, core, default_tz)

    overrides: list[Override] = []
    for item in exceptions:
        original = exception_start(item, core, default_tz)
        if item.get("status") == "cancelled":
            exdates.append(original)  # 그 회차만 삭제한 경우
        else:
            overrides.append(Override(original, _core_from_item(item, default_tz)))

    return make_event(core, rrules, exdates, rdates, overrides)


def google_modified(item: dict) -> datetime | None:
    """구글이 기록한 최종 수정 시각(UTC)."""
    raw = item.get("updated")
    if not raw:
        return None
    try:
        return as_utc(datetime.fromisoformat(raw))
    except ValueError:
        return None


# ---------------------------------------------------------------- 쓰기


def _time_node(when: When, tzid: str | None) -> dict:
    # 쓰지 않는 쪽을 None 으로 명시해야, 수정(patch) 때 종일↔시간 전환이 반영됩니다.
    if is_timed(when):
        zone = require_zone(tzid or DEFAULT_TZ)
        return {"dateTime": when.astimezone(zone).isoformat(), "timeZone": zone.key, "date": None}
    return {"date": when.isoformat(), "dateTime": None, "timeZone": None}


def _core_body(core: Core) -> dict:
    return {
        "summary": core.summary,
        "description": core.description,
        "location": core.location,
        "start": _time_node(core.start, core.tzid),
        "end": _time_node(core.end, core.tzid),
    }


def _date_line(name: str, whens: tuple[When, ...], core: Core) -> str:
    values = ",".join(format_local(w, core.tzid) for w in whens)
    if core.all_day:
        return f"{name};VALUE=DATE:{values}"
    return f"{name};TZID={core.tzid}:{values}"


def recurrence_lines(event: Event) -> list[str]:
    """구글의 `recurrence` 필드에 넣는 줄 목록."""
    lines = [f"RRULE:{rule}" for rule in event.rrules]
    if event.exdates:
        lines.append(_date_line("EXDATE", event.exdates, event.core))
    if event.rdates:
        lines.append(_date_line("RDATE", event.rdates, event.core))
    return lines


def event_to_google(event: Event, *, naver_uid: str | None = None) -> dict:
    """공통 모델을 구글 이벤트 본문으로 만듭니다(생성과 수정에 모두 사용).

    알림·색상·참석자 등 여기 없는 항목은 구글에 있던 값이 그대로 유지됩니다.
    개별 회차 수정은 `override_bodies` 로 따로 만듭니다.
    """
    body = _core_body(event.core)
    body["recurrence"] = recurrence_lines(event)
    if naver_uid:
        body["extendedProperties"] = {"private": {LINK_PROPERTY: naver_uid}}
    return body


def override_bodies(event: Event) -> list[tuple[dict, dict]]:
    """개별 회차 수정 목록: (원래 시작 시각 노드, 그 회차에 덮어쓸 본문)."""
    return [
        (_time_node(o.original_start, event.core.tzid), _core_body(o.core))
        for o in event.overrides
    ]


def occurrence_body(core: Core, original_start: When) -> dict:
    """한 회차를 반복 일정의 원래 모습으로 되돌리는 본문."""
    end = original_start + (core.end - core.start)
    return _core_body(replace(core, start=original_start, end=end))


def instance_id(master_id: str, original_start: When) -> str:
    """반복 일정의 한 회차가 구글에서 갖는 ID(구글의 표기 규칙)."""
    return f"{master_id}_{when_key(original_start)}"


def without_nulls(body: dict) -> dict:
    """새로 만들 때는 '비움' 표시(None)가 필요 없으므로 뺍니다."""
    cleaned: dict = {}
    for key, value in body.items():
        if isinstance(value, dict):
            value = without_nulls(value)
        if value is not None:
            cleaned[key] = value
    return cleaned
