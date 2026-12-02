"""네이버(CalDAV)의 ICS 텍스트 ↔ 공통 모델 변환."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from icalendar import Calendar, Timezone, vRecur
from icalendar import Event as VEvent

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
from .timeutil import DEFAULT_TZ, as_utc, localize, normalize_rrule, require_zone

PRODID = "-//calsync//naver-google-sync//KO"
GOOGLE_ID_PROPERTY = "X-CALSYNC-GOOGLE-ID"

# 우리가 직접 관리하는 속성. 나머지(네이버 전용 속성, 알림 등)는 건드리지 않습니다.
_CORE_PROPS = ("SUMMARY", "DESCRIPTION", "LOCATION", "DTSTART", "DTEND", "DURATION")
_RECUR_PROPS = ("RRULE", "EXDATE", "RDATE")

# 한국 표준시는 서머타임이 없어 가장 단순한 정의면 충분합니다.
_SEOUL_VTIMEZONE = (
    "BEGIN:VTIMEZONE\r\n"
    "TZID:Asia/Seoul\r\n"
    "BEGIN:STANDARD\r\n"
    "DTSTART:19700101T000000\r\n"
    "TZNAME:KST\r\n"
    "TZOFFSETFROM:+0900\r\n"
    "TZOFFSETTO:+0900\r\n"
    "END:STANDARD\r\n"
    "END:VTIMEZONE\r\n"
)


@dataclass(frozen=True)
class ParsedIcs:
    uid: str
    event: Event
    last_modified: datetime | None  # UTC
    google_id: str | None  # 구글에서 만들어져 넘어온 일정이면 그 구글 ID


# ---------------------------------------------------------------- 읽기


def _as_list(value: object) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _first(component, name: str):
    values = _as_list(component.get(name))
    return values[0] if values else None


def _read_dt(component, name: str) -> tuple[object, str | None]:
    """속성의 (값, TZID) 를 읽습니다. 값이 깨져 있으면 ConversionError."""
    prop = _first(component, name)
    if prop is None:
        return None, None
    try:
        return prop.dt, prop.params.get("TZID")
    except Exception as exc:  # noqa: BLE001 - 깨진 속성은 종류와 무관하게 변환 실패
        raise ConversionError(f"{name} 값을 해석할 수 없습니다") from exc


def _align(value: When, tzid_hint: str | None, start: When, default_tz: str) -> When:
    """반복 관련 날짜(EXDATE 등)를 일정 본체와 같은 형식으로 맞춥니다."""
    if is_timed(start):
        if not isinstance(value, datetime):
            # 날짜만 적힌 경우: 그날의 회차(시작 시각)로 해석
            return start.replace(year=value.year, month=value.month, day=value.day)
        when, _ = localize(value, tzid_hint, default_tz)
        return when.astimezone(start.tzinfo)
    if isinstance(value, datetime):
        when, _ = localize(value, tzid_hint, default_tz)
        return when.date()
    return value


def core_from_component(component, default_tz: str = DEFAULT_TZ) -> Core:
    start_raw, start_tzid = _read_dt(component, "DTSTART")
    if start_raw is None:
        raise ConversionError("시작 시각(DTSTART)이 없습니다")
    start, tzid = localize(start_raw, start_tzid, default_tz)

    end_raw, end_tzid = _read_dt(component, "DTEND")
    if end_raw is not None:
        if isinstance(end_raw, datetime) != isinstance(start_raw, datetime):
            raise ConversionError("시작과 종료의 형식(종일/시간)이 서로 다릅니다")
        end, _ = localize(end_raw, end_tzid, default_tz)
        if is_timed(end):
            end = end.astimezone(start.tzinfo)
    else:
        duration, _ = _read_dt(component, "DURATION")
        if isinstance(duration, timedelta) and is_timed(start):
            end = (start.astimezone(timezone.utc) + duration).astimezone(start.tzinfo)
        elif isinstance(duration, timedelta):
            end = start + duration
        elif is_timed(start):
            end = start
        else:
            end = start + timedelta(days=1)
    if not is_timed(start) and end <= start:
        end = start + timedelta(days=1)  # 종일 일정은 최소 하루

    return Core(
        summary=clean_text(_first(component, "SUMMARY")),
        start=start,
        end=end,
        tzid=tzid,
        description=clean_text(_first(component, "DESCRIPTION")),
        location=clean_text(_first(component, "LOCATION")),
    )


def _read_date_list(component, name: str, core: Core, default_tz: str) -> list[When]:
    result: list[When] = []
    for prop in _as_list(component.get(name)):
        try:
            items = [(item.dt, prop.params.get("TZID")) for item in prop.dts]
        except Exception as exc:  # noqa: BLE001
            raise ConversionError(f"{name} 값을 해석할 수 없습니다") from exc
        for value, tzid in items:
            if isinstance(value, tuple):
                raise ConversionError(f"{name} 의 기간(PERIOD) 형식은 지원하지 않습니다")
            result.append(_align(value, tzid, core.start, default_tz))
    return result


def recurrence_from_component(
    component, core: Core, default_tz: str = DEFAULT_TZ
) -> tuple[list[str], list[When], list[When]]:
    """(RRULE 목록, 제외 날짜, 추가 날짜) 를 읽습니다. 구글 변환에서도 같이 씁니다."""
    if component.get("EXRULE") is not None:
        raise ConversionError("EXRULE(제외 규칙)은 지원하지 않습니다")
    rrules: list[str] = []
    for rule in _as_list(component.get("RRULE")):
        if not isinstance(rule, vRecur):
            raise ConversionError("반복 규칙(RRULE)을 해석할 수 없습니다")
        rrules.append(
            normalize_rrule(
                rule.to_ical().decode("utf-8"),
                all_day=core.all_day,
                tzid=core.tzid or default_tz,
            )
        )
    exdates = _read_date_list(component, "EXDATE", core, default_tz)
    rdates = _read_date_list(component, "RDATE", core, default_tz)
    return rrules, exdates, rdates


def _split_vevents(calendar) -> tuple[object, list]:
    vevents = [c for c in calendar.walk("VEVENT")]
    if not vevents:
        raise ConversionError("일정(VEVENT)이 없는 항목입니다")
    masters = [c for c in vevents if c.get("RECURRENCE-ID") is None]
    if not masters:
        raise ConversionError("반복 일정의 원본 없이 개별 회차만 있는 항목입니다")
    if len(masters) > 1:
        raise ConversionError("한 항목에 일정이 여러 개 들어 있습니다")
    return masters[0], [c for c in vevents if c.get("RECURRENCE-ID") is not None]


def _latest_stamp(components: list, name: str) -> datetime | None:
    stamps = []
    for component in components:
        try:
            value, _ = _read_dt(component, name)
        except ConversionError:
            continue
        stamp = as_utc(value)
        if stamp is not None:
            stamps.append(stamp)
    return max(stamps) if stamps else None


def uid_of(text: str) -> str | None:
    """ICS 원문에서 UID 만 꺼냅니다. 나머지가 깨져 있어도 UID 는 읽을 수 있을 때가 많습니다."""
    try:
        for component in Calendar.from_ical(text).walk("VEVENT"):
            uid = clean_text(_first(component, "UID"))
            if uid:
                return uid
    except Exception:  # noqa: BLE001
        pass
    return None


def parse_ics(text: str, default_tz: str = DEFAULT_TZ) -> ParsedIcs:
    """ICS 한 건(네이버의 일정 리소스 하나)을 공통 모델로 바꿉니다."""
    try:
        calendar = Calendar.from_ical(text)
    except Exception as exc:  # noqa: BLE001
        raise ConversionError("ICS 형식을 읽을 수 없습니다") from exc

    master, override_components = _split_vevents(calendar)
    uid = clean_text(_first(master, "UID"))
    if not uid:
        raise ConversionError("UID 가 없습니다")

    core = core_from_component(master, default_tz)
    rrules, exdates, rdates = recurrence_from_component(master, core, default_tz)

    overrides: list[Override] = []
    if override_components and not (rrules or rdates):
        raise ConversionError("반복 규칙이 없는데 개별 회차 수정이 들어 있습니다")
    for component in override_components:
        marker = _first(component, "RECURRENCE-ID")
        if marker.params.get("RANGE"):
            raise ConversionError("'이 회차 이후 모두' 형태의 수정은 지원하지 않습니다")
        raw, tzid = _read_dt(component, "RECURRENCE-ID")
        original = _align(raw, tzid, core.start, default_tz)
        if clean_text(_first(component, "STATUS")).upper() == "CANCELLED":
            exdates.append(original)
            continue
        overrides.append(Override(original, core_from_component(component, default_tz)))

    everything = [master, *override_components]
    google_id = clean_text(_first(master, GOOGLE_ID_PROPERTY)) or None
    return ParsedIcs(
        uid=uid,
        event=make_event(core, rrules, exdates, rdates, overrides),
        last_modified=_latest_stamp(everything, "LAST-MODIFIED")
        or _latest_stamp(everything, "DTSTAMP"),
        google_id=google_id,
    )


# ---------------------------------------------------------------- 쓰기


def _in_zone(when: When, tzid: str | None) -> When:
    if is_timed(when):
        return when.astimezone(require_zone(tzid or DEFAULT_TZ))
    return when


def _replace(component, name: str, value: object) -> None:
    component.pop(name, None)
    if value is not None:
        component.add(name, value)


def _apply_core(component, core: Core) -> None:
    for name in _CORE_PROPS:
        component.pop(name, None)
    component.add("SUMMARY", core.summary)
    if core.description:
        component.add("DESCRIPTION", core.description)
    if core.location:
        component.add("LOCATION", core.location)
    component.add("DTSTART", _in_zone(core.start, core.tzid))
    component.add("DTEND", _in_zone(core.end, core.tzid))


def _apply_stamps(component, uid: str, now: datetime) -> None:
    _replace(component, "UID", uid)
    if component.get("CREATED") is None:
        component.add("CREATED", now)
    _replace(component, "DTSTAMP", now)
    _replace(component, "LAST-MODIFIED", now)
    if component.get("SEQUENCE") is not None:
        try:
            sequence = int(_first(component, "SEQUENCE")) + 1
        except (TypeError, ValueError):
            sequence = 1
        _replace(component, "SEQUENCE", sequence)


def build_ics(
    event: Event,
    uid: str,
    *,
    base_ics: str | None = None,
    google_id: str | None = None,
    now: datetime | None = None,
) -> str:
    """공통 모델을 ICS 텍스트로 만듭니다.

    `base_ics` 에 네이버의 기존 원본을 주면, 우리가 관리하는 항목(제목·시간·장소·
    설명·반복)만 바꾸고 알림이나 네이버 전용 속성은 그대로 둡니다.
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)

    calendar = None
    master = None
    old_overrides: dict[str, object] = {}
    if base_ics:
        try:
            calendar = Calendar.from_ical(base_ics)
            master, old = _split_vevents(calendar)
        except Exception:  # noqa: BLE001 - 원본이 깨져 있으면 새로 만듭니다
            calendar, master, old = None, None, []
        for component in old:
            try:
                raw, tzid = _read_dt(component, "RECURRENCE-ID")
                key = _align(raw, tzid, event.core.start, DEFAULT_TZ)
                old_overrides[when_key(key)] = component
            except Exception:  # noqa: BLE001
                continue
    if calendar is None:
        calendar = Calendar()
        calendar.add("PRODID", PRODID)
        calendar.add("VERSION", "2.0")
    else:
        calendar.subcomponents = [
            c for c in calendar.subcomponents if c.name not in ("VEVENT", "VTIMEZONE")
        ]

    master = master if master is not None else VEvent()
    _apply_core(master, event.core)
    for name in _RECUR_PROPS:
        master.pop(name, None)
    for rule in event.rrules:
        master.add("RRULE", vRecur.from_ical(rule))
    tzid = event.core.tzid
    if event.exdates:
        master.add("EXDATE", [_in_zone(w, tzid) for w in event.exdates])
    if event.rdates:
        master.add("RDATE", [_in_zone(w, tzid) for w in event.rdates])
    if google_id:
        _replace(master, GOOGLE_ID_PROPERTY, google_id)
    _apply_stamps(master, uid, now)

    components = [master]
    for override in event.overrides:
        component = old_overrides.get(when_key(override.original_start)) or VEvent()
        _replace(component, "RECURRENCE-ID", _in_zone(override.original_start, tzid))
        _apply_core(component, override.core)
        _apply_stamps(component, uid, now)
        components.append(component)

    used = {tzid, *(o.core.tzid for o in event.overrides)} - {None}
    if "Asia/Seoul" in used:
        calendar.add_component(Timezone.from_ical(_SEOUL_VTIMEZONE))
    for component in components:
        calendar.add_component(component)
    if used - {"Asia/Seoul"}:
        calendar.add_missing_timezones()
    return calendar.to_ical().decode("utf-8")
