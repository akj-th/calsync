"""네이버와 구글이 공통으로 쓰는 일정 모델.

양쪽 형식(ICS, 구글 JSON)을 모두 이 모델로 바꾼 뒤 비교하고, 다시 각 형식으로
내보냅니다. 같은 내용이면 어느 쪽에서 읽어도 같은 해시가 나오도록 값을 정리합니다.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Iterable, Union

# 종일 일정은 date, 시간 일정은 시간대가 붙은 datetime 으로 표현합니다.
When = Union[date, datetime]


class ConversionError(Exception):
    """일정 한 건을 변환할 수 없을 때. 이 일정만 건너뛰고 나머지는 계속 처리합니다."""


def is_timed(when: When) -> bool:
    return isinstance(when, datetime)


def clean_text(value: object) -> str:
    """줄바꿈 표기와 끝 공백 차이로 '수정됨'으로 오인하지 않도록 정리합니다."""
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


@dataclass(frozen=True)
class Core:
    """일정 한 건(또는 반복 일정의 한 회차)의 내용."""

    summary: str
    start: When
    end: When  # 끝나는 시각. 종일 일정은 마지막 날의 다음 날
    tzid: str | None = None  # 시간 일정의 시간대 이름(예: Asia/Seoul). 종일 일정은 None
    description: str = ""
    location: str = ""

    def __post_init__(self) -> None:
        if is_timed(self.start) != is_timed(self.end):
            raise ConversionError("시작과 종료의 형식(종일/시간)이 서로 다릅니다")
        if is_timed(self.start):
            if self.start.tzinfo is None or self.end.tzinfo is None or not self.tzid:
                raise ConversionError("시간 일정에 시간대 정보가 없습니다")
        elif self.tzid is not None:
            raise ConversionError("종일 일정에는 시간대를 지정하지 않습니다")
        if self.end < self.start:
            raise ConversionError("종료가 시작보다 빠릅니다")

    @property
    def all_day(self) -> bool:
        return not is_timed(self.start)


@dataclass(frozen=True)
class Override:
    """반복 일정 중 한 회차만 따로 고친 내용."""

    original_start: When  # 원래 그 회차가 시작하던 시각
    core: Core


@dataclass(frozen=True)
class Event:
    core: Core
    rrules: tuple[str, ...] = ()  # 정리된 RRULE 값(앞의 'RRULE:' 제외)
    exdates: tuple[When, ...] = ()  # 반복에서 빠지는 회차
    rdates: tuple[When, ...] = ()  # 반복에 추가되는 회차
    overrides: tuple[Override, ...] = ()

    @property
    def is_recurring(self) -> bool:
        return bool(self.rrules or self.rdates)


def when_key(when: When) -> str:
    """정렬과 비교에 쓰는 문자열. 시간 일정은 UTC 기준 순간으로 맞춥니다."""
    if is_timed(when):
        return when.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return when.strftime("%Y%m%d")


def sorted_whens(values: Iterable[When]) -> tuple[When, ...]:
    """중복을 없애고 시간순으로 정렬합니다."""
    unique = {when_key(v): v for v in values}
    return tuple(unique[k] for k in sorted(unique))


def _same_as_default(override: Override, core: Core) -> bool:
    """'개별 회차 수정'이지만 실제로는 원래 회차와 내용이 같은 경우.

    한쪽 서비스에서 회차 수정을 되돌리면 이런 껍데기만 남을 수 있어, 없는 것으로 봅니다.
    """
    own = override.core
    if (own.summary, own.description, own.location) != (
        core.summary,
        core.description,
        core.location,
    ):
        return False
    if own.all_day != core.all_day:
        return False
    if when_key(own.start) != when_key(override.original_start):
        return False
    return (own.end - own.start) == (core.end - core.start)


def make_event(
    core: Core,
    rrules: Iterable[str] = (),
    exdates: Iterable[When] = (),
    rdates: Iterable[When] = (),
    overrides: Iterable[Override] = (),
) -> Event:
    """순서 차이로 해시가 달라지지 않도록 목록을 정렬해서 Event 를 만듭니다."""
    overrides = list(overrides)
    by_start = {
        when_key(o.original_start): o for o in overrides if not _same_as_default(o, core)
    }
    # 네이버는 한 회차를 따로 고치면, 그 회차를 '원래 자리에서 빠짐(EXDATE)'으로도 함께 적습니다
    # (실제 계정으로 확인). 따로 고친 회차는 없어진 것이 아니므로 제외 목록에서 뺍니다.
    # 이걸 그대로 구글에 넘기면 구글은 그 회차를 아예 지워 버립니다.
    overridden = {when_key(o.original_start) for o in overrides}
    exdates = [w for w in exdates if when_key(w) not in overridden]
    return Event(
        core=core,
        rrules=tuple(rrules),
        exdates=sorted_whens(exdates),
        rdates=sorted_whens(rdates),
        overrides=tuple(by_start[k] for k in sorted(by_start)),
    )


def _core_payload(core: Core, with_tz: bool) -> dict:
    return {
        "summary": core.summary,
        "description": core.description,
        "location": core.location,
        "all_day": core.all_day,
        "start": when_key(core.start),
        "end": when_key(core.end),
        # 시간대 이름은 반복 일정에서만 결과가 달라지므로 그때만 비교합니다.
        "tz": core.tzid if with_tz else None,
    }


def content_hash(event: Event) -> str:
    """일정 내용의 지문. 양쪽 내용이 같은지 비교할 때 씁니다."""
    payload = {
        "core": _core_payload(event.core, event.is_recurring),
        "rrules": list(event.rrules),
        "exdates": [when_key(w) for w in event.exdates],
        "rdates": [when_key(w) for w in event.rdates],
        "overrides": [
            [when_key(o.original_start), _core_payload(o.core, False)]
            for o in event.overrides
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
