"""시간대와 반복 규칙(RRULE)을 한 가지 표기로 맞추는 도구."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo

from .model import ConversionError, When

DEFAULT_TZ = "Asia/Seoul"

_UTC_NAMES = {"UTC", "ETC/UTC", "GMT", "ETC/GMT", "Z"}


@lru_cache(maxsize=None)
def get_zone(name: str | None) -> ZoneInfo | None:
    """IANA 시간대 이름이면 ZoneInfo 를, 아니면 None 을 돌려줍니다."""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - 잘못된 이름은 종류와 상관없이 '모름'으로 처리
        return None


def require_zone(name: str) -> ZoneInfo:
    zone = get_zone(name)
    if zone is None:
        raise ConversionError(f"알 수 없는 시간대: {name}")
    return zone


def localize(value: When, tzid_hint: str | None, default_tz: str) -> tuple[When, str | None]:
    """날짜/시각 값을 모델 형식으로 맞춥니다.

    - 종일(date)은 그대로 둡니다.
    - 시간대가 없는 시각과 UTC 시각은 기본 시간대(Asia/Seoul)로 옮깁니다.
    - 그 밖에는 원래 시간대를 유지합니다.
    돌려주는 값은 (값, 시간대 이름) 입니다.
    """
    if not isinstance(value, datetime):
        return value, None
    default_zone = require_zone(default_tz)
    if value.tzinfo is None:
        hinted = get_zone(tzid_hint)
        if hinted is not None and hinted.key.upper() not in _UTC_NAMES:
            return value.replace(tzinfo=hinted), hinted.key
        if hinted is not None:
            return value.replace(tzinfo=hinted).astimezone(default_zone), default_tz
        return value.replace(tzinfo=default_zone), default_tz
    key = getattr(value.tzinfo, "key", None) or tzid_hint
    if value.utcoffset() == timedelta(0) and (key is None or key.upper() in _UTC_NAMES):
        return value.astimezone(default_zone), default_tz
    zone = get_zone(key)
    if zone is None:
        return value.astimezone(default_zone), default_tz
    return value.astimezone(zone), zone.key


_DATE = re.compile(r"\d{8}")
_LOCAL = re.compile(r"\d{8}T\d{6}")
_UTC = re.compile(r"\d{8}T\d{6}Z")


def _normalize_until(value: str, all_day: bool, zone: tzinfo) -> str:
    """UNTIL 을 종일 일정은 날짜, 시간 일정은 UTC 시각으로 통일합니다."""
    if _DATE.fullmatch(value):
        day = datetime.strptime(value, "%Y%m%d").date()
        if all_day:
            return value
        end_of_day = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=zone)
        return end_of_day.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if _UTC.fullmatch(value):
        moment = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    elif _LOCAL.fullmatch(value):
        moment = datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=zone)
    else:
        raise ConversionError(f"RRULE 의 UNTIL 값을 해석할 수 없습니다: {value}")
    if all_day:
        return moment.astimezone(zone).strftime("%Y%m%d")
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def normalize_rrule(value: str, *, all_day: bool, tzid: str) -> str:
    """RRULE 값을 비교 가능한 한 가지 표기로 정리합니다.

    `tzid` 는 시간 일정이면 그 일정의 시간대, 종일 일정이면 기본 시간대입니다.
    """
    text = value.strip()
    if text.upper().startswith("RRULE:"):
        text = text[6:]
    parts: dict[str, str] = {}
    for chunk in text.split(";"):
        if not chunk.strip():
            continue
        name, sep, val = chunk.partition("=")
        if not sep or not val.strip():
            raise ConversionError(f"RRULE 형식이 올바르지 않습니다: {value}")
        parts[name.strip().upper()] = val.strip().upper()
    if "FREQ" not in parts:
        raise ConversionError(f"RRULE 에 FREQ 가 없습니다: {value}")
    if "UNTIL" in parts and "COUNT" in parts:
        raise ConversionError("RRULE 에 UNTIL 과 COUNT 가 함께 있습니다")
    if "UNTIL" in parts:
        parts["UNTIL"] = _normalize_until(parts["UNTIL"], all_day, require_zone(tzid))
    if parts.get("INTERVAL") == "1":
        del parts["INTERVAL"]  # 기본값이라 있으나 없으나 같은 규칙
    ordered = ["FREQ"] + sorted(k for k in parts if k != "FREQ")
    return ";".join(f"{k}={parts[k]}" for k in ordered)


def format_local(when: When, tzid: str | None) -> str:
    """ICS 표기(YYYYMMDD 또는 YYYYMMDDTHHMMSS)로 바꿉니다. 시각은 해당 시간대 기준."""
    if isinstance(when, datetime):
        return when.astimezone(require_zone(tzid or DEFAULT_TZ)).strftime("%Y%m%dT%H%M%S")
    return when.strftime("%Y%m%d")


def as_utc(value: datetime | date | None) -> datetime | None:
    """수정 시각 비교용. 시간대가 없으면 UTC 로 간주합니다."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
