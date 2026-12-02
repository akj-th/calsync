"""네이버 ICS ↔ 공통 모델 변환 테스트."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from calsync.ics_convert import build_ics, parse_ics
from calsync.model import ConversionError, Core, Override, content_hash, make_event

SEOUL = ZoneInfo("Asia/Seoul")


def ics(*lines: str, extra: str = "") -> str:
    body = "\r\n".join(("UID:test-1@naver.com", "DTSTAMP:20261101T000000Z", *lines))
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//NAVER//KO\r\n"
        f"BEGIN:VEVENT\r\n{body}\r\nEND:VEVENT\r\n{extra}END:VCALENDAR\r\n"
    )


def seoul(*args: int) -> datetime:
    return datetime(*args, tzinfo=SEOUL)


# ---------------------------------------------------------------- 읽기


def test_timed_event_in_seoul():
    parsed = parse_ics(
        ics(
            "SUMMARY:가족 저녁",
            "DESCRIPTION:첫 줄\\n둘째 줄",
            "LOCATION:서울",
            "DTSTART;TZID=Asia/Seoul:20261201T183000",
            "DTEND;TZID=Asia/Seoul:20261201T200000",
        )
    )
    core = parsed.event.core
    assert parsed.uid == "test-1@naver.com"
    assert core.summary == "가족 저녁"
    assert core.description == "첫 줄\n둘째 줄"
    assert core.location == "서울"
    assert core.start == seoul(2026, 12, 1, 18, 30)
    assert core.end == seoul(2026, 12, 1, 20, 0)
    assert core.tzid == "Asia/Seoul"
    assert not core.all_day


def test_all_day_event_keeps_dates_and_exclusive_end():
    core = parse_ics(
        ics("SUMMARY:여행", "DTSTART;VALUE=DATE:20261224", "DTEND;VALUE=DATE:20261227")
    ).event.core
    assert core.all_day
    assert core.start == date(2026, 12, 24)
    assert core.end == date(2026, 12, 27)  # 26일까지인 일정의 종료는 27일
    assert core.tzid is None


@pytest.mark.parametrize(
    "lines",
    [
        ("DTSTART;VALUE=DATE:20261224",),  # 종료 없음
        ("DTSTART;VALUE=DATE:20261224", "DTEND;VALUE=DATE:20261224"),  # 종료 = 시작
    ],
)
def test_all_day_event_lasts_at_least_one_day(lines):
    core = parse_ics(ics("SUMMARY:기념일", *lines)).event.core
    assert (core.start, core.end) == (date(2026, 12, 24), date(2026, 12, 25))


def test_time_without_timezone_is_treated_as_seoul():
    core = parse_ics(ics("DTSTART:20261201T100000", "DTEND:20261201T110000")).event.core
    assert core.start == seoul(2026, 12, 1, 10)
    assert core.tzid == "Asia/Seoul"


def test_utc_time_is_shown_in_seoul_time():
    core = parse_ics(ics("DTSTART:20261201T010000Z", "DTEND:20261201T020000Z")).event.core
    assert core.tzid == "Asia/Seoul"
    assert core.start.hour == 10  # 01:00 UTC = 10:00 KST
    assert core.start == datetime(2026, 12, 1, 1, tzinfo=timezone.utc)


def test_other_timezone_is_kept():
    core = parse_ics(
        ics("DTSTART;TZID=America/New_York:20261201T090000", "DTEND;TZID=America/New_York:20261201T100000")
    ).event.core
    assert core.tzid == "America/New_York"
    assert core.start.hour == 9


def test_duration_instead_of_end():
    core = parse_ics(ics("DTSTART;TZID=Asia/Seoul:20261201T100000", "DURATION:PT90M")).event.core
    assert core.end == seoul(2026, 12, 1, 11, 30)


def test_timed_event_without_end_has_zero_length():
    core = parse_ics(ics("DTSTART;TZID=Asia/Seoul:20261201T100000")).event.core
    assert core.end == core.start


def test_recurrence_rule_is_normalized():
    event = parse_ics(
        ics(
            "DTSTART;TZID=Asia/Seoul:20261201T100000",
            "DTEND;TZID=Asia/Seoul:20261201T110000",
            "RRULE:INTERVAL=1;UNTIL=20261231T145959Z;BYDAY=TU;FREQ=WEEKLY",
        )
    ).event
    assert event.rrules == ("FREQ=WEEKLY;BYDAY=TU;UNTIL=20261231T145959Z",)
    assert event.is_recurring


def test_until_without_timezone_becomes_utc_for_timed_events():
    event = parse_ics(
        ics(
            "DTSTART;TZID=Asia/Seoul:20261201T100000",
            "DTEND;TZID=Asia/Seoul:20261201T110000",
            "RRULE:FREQ=DAILY;UNTIL=20261205T100000",
        )
    ).event
    assert event.rrules == ("FREQ=DAILY;UNTIL=20261205T010000Z",)


def test_until_becomes_a_date_for_all_day_events():
    event = parse_ics(
        ics("DTSTART;VALUE=DATE:20261201", "RRULE:FREQ=YEARLY;UNTIL=20301201T145959Z")
    ).event
    assert event.rrules == ("FREQ=YEARLY;UNTIL=20301201",)


def test_excluded_dates_are_merged_and_sorted():
    event = parse_ics(
        ics(
            "DTSTART;TZID=Asia/Seoul:20261201T100000",
            "DTEND;TZID=Asia/Seoul:20261201T110000",
            "RRULE:FREQ=WEEKLY",
            "EXDATE;TZID=Asia/Seoul:20261215T100000,20261208T100000",
            "EXDATE:20261208T010000Z",  # 같은 순간을 UTC 로 적은 중복
        )
    ).event
    assert event.exdates == (seoul(2026, 12, 8, 10), seoul(2026, 12, 15, 10))


OVERRIDES = (
    "BEGIN:VEVENT\r\nUID:test-1@naver.com\r\n"
    "RECURRENCE-ID;TZID=Asia/Seoul:20261208T100000\r\n"
    "DTSTART;TZID=Asia/Seoul:20261208T140000\r\nDTEND;TZID=Asia/Seoul:20261208T150000\r\n"
    "SUMMARY:시간 바뀐 회차\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nUID:test-1@naver.com\r\n"
    "RECURRENCE-ID;TZID=Asia/Seoul:20261215T100000\r\n"
    "DTSTART;TZID=Asia/Seoul:20261215T100000\r\nDTEND;TZID=Asia/Seoul:20261215T110000\r\n"
    "STATUS:CANCELLED\r\nSUMMARY:취소된 회차\r\nEND:VEVENT\r\n"
)


def test_changed_and_cancelled_occurrences():
    event = parse_ics(
        ics(
            "SUMMARY:주간 모임",
            "DTSTART;TZID=Asia/Seoul:20261201T100000",
            "DTEND;TZID=Asia/Seoul:20261201T110000",
            "RRULE:FREQ=WEEKLY",
            extra=OVERRIDES,
        )
    ).event
    assert event.exdates == (seoul(2026, 12, 15, 10),)  # 취소된 회차는 제외 날짜로
    assert len(event.overrides) == 1
    changed = event.overrides[0]
    assert changed.original_start == seoul(2026, 12, 8, 10)
    assert changed.core.start == seoul(2026, 12, 8, 14)
    assert changed.core.summary == "시간 바뀐 회차"


def test_last_modified_is_read_as_utc():
    parsed = parse_ics(ics("DTSTART;VALUE=DATE:20261201", "LAST-MODIFIED:20261120T031500Z"))
    assert parsed.last_modified == datetime(2026, 11, 20, 3, 15, tzinfo=timezone.utc)


def test_last_modified_falls_back_to_dtstamp():
    parsed = parse_ics(ics("DTSTART;VALUE=DATE:20261201"))
    assert parsed.last_modified == datetime(2026, 11, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "text",
    [
        "이건 ICS 가 아닙니다",
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VTODO\r\nUID:t\r\nSUMMARY:할 일\r\nEND:VTODO\r\nEND:VCALENDAR\r\n",
        ics("SUMMARY:시작 없음"),
        ics("DTSTART:날짜아님"),
        ics("DTSTART;VALUE=DATE:20261201", "RRULE:FREQ=LUNAR;INTERVAL=1"),
        ics("DTSTART;VALUE=DATE:20261201", "DTEND;TZID=Asia/Seoul:20261201T100000"),
        ics("DTSTART;TZID=Asia/Seoul:20261201T100000", "DTEND;TZID=Asia/Seoul:20261201T090000"),
        ics("DTSTART:20261201T100000Z", "RDATE;VALUE=PERIOD:20261202T100000Z/PT1H"),
        ics("DTSTART;VALUE=DATE:20261201", "RECURRENCE-ID;VALUE=DATE:20261201"),  # 원본 없는 회차
        ics(
            "DTSTART;TZID=Asia/Seoul:20261201T100000",
            "RRULE:FREQ=DAILY",
            extra=OVERRIDES.replace("RECURRENCE-ID;", "RECURRENCE-ID;RANGE=THISANDFUTURE;", 1),
        ),
    ],
)
def test_unconvertible_events_raise_conversion_error(text):
    # 어떤 깨진 입력이든 ConversionError 하나로 모여야, 그 일정만 건너뛰고 계속할 수 있습니다.
    with pytest.raises(ConversionError):
        parse_ics(text)


# ---------------------------------------------------------------- 쓰기


def weekly_event():
    core = Core(
        summary="주간 모임, 쉼표; 포함",
        start=seoul(2026, 12, 1, 10),
        end=seoul(2026, 12, 1, 11),
        tzid="Asia/Seoul",
        description="첫 줄\n둘째 줄",
        location="서울",
    )
    changed = Core(
        summary="시간 바뀐 회차",
        start=seoul(2026, 12, 8, 14),
        end=seoul(2026, 12, 8, 15),
        tzid="Asia/Seoul",
    )
    return make_event(
        core,
        rrules=["FREQ=WEEKLY;BYDAY=TU;UNTIL=20261231T145959Z"],
        exdates=[seoul(2026, 12, 15, 10)],
        overrides=[Override(seoul(2026, 12, 8, 10), changed)],
    )


def test_new_ics_reads_back_identically():
    event = weekly_event()
    text = build_ics(event, "g123@google.com", google_id="g123")
    parsed = parse_ics(text)
    assert parsed.uid == "g123@google.com"
    assert parsed.google_id == "g123"
    assert parsed.event == event
    assert "BEGIN:VTIMEZONE" in text and "TZID:Asia/Seoul" in text
    assert "DTSTART;TZID=Asia/Seoul:20261201T100000" in text


def test_all_day_ics_uses_date_values():
    event = make_event(
        Core(summary="여행", start=date(2026, 12, 24), end=date(2026, 12, 27)),
        rrules=["FREQ=YEARLY"],
        exdates=[date(2027, 12, 24)],
    )
    text = build_ics(event, "uid-1")
    assert "DTSTART;VALUE=DATE:20261224" in text
    assert "DTEND;VALUE=DATE:20261227" in text
    assert "EXDATE;VALUE=DATE:20271224" in text
    assert "VTIMEZONE" not in text
    assert parse_ics(text).event == event


def test_other_timezone_gets_its_definition_and_survives():
    zone = ZoneInfo("America/New_York")
    core = Core(
        summary="화상 통화",
        start=datetime(2026, 12, 1, 9, tzinfo=zone),
        end=datetime(2026, 12, 1, 10, tzinfo=zone),
        tzid="America/New_York",
    )
    text = build_ics(make_event(core, rrules=["FREQ=WEEKLY"]), "uid-2")
    assert "TZID:America/New_York" in text
    assert parse_ics(text).event.core.tzid == "America/New_York"


def test_update_keeps_naver_only_data():
    original = ics(
        "SUMMARY:원래 제목",
        "LOCATION:지울 장소",
        "DTSTART;TZID=Asia/Seoul:20261201T100000",
        "DTEND;TZID=Asia/Seoul:20261201T110000",
        "SEQUENCE:3",
        "X-NAVER-STICKER:12",
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        "TRIGGER:-PT10M",
        "DESCRIPTION:알림",
        "END:VALARM",
    )
    new = make_event(
        Core(
            summary="바뀐 제목",
            start=seoul(2026, 12, 2, 9),
            end=seoul(2026, 12, 2, 10),
            tzid="Asia/Seoul",
        )
    )
    now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    text = build_ics(new, "test-1@naver.com", base_ics=original, now=now)

    assert parse_ics(text).event == new
    assert "X-NAVER-STICKER:12" in text  # 네이버 전용 속성 유지
    assert "BEGIN:VALARM" in text and "TRIGGER:-PT10M" in text  # 알림 유지
    assert "지울 장소" not in text  # 비운 항목은 실제로 사라짐
    assert "SEQUENCE:4" in text
    assert "LAST-MODIFIED:20261201T000000Z" in text
    assert text.count("BEGIN:VEVENT") == 1


def test_same_content_gives_same_hash_regardless_of_notation():
    as_local = parse_ics(
        ics("SUMMARY:회의 ", "DTSTART;TZID=Asia/Seoul:20261201T100000", "DTEND;TZID=Asia/Seoul:20261201T110000")
    )
    as_utc = parse_ics(ics("SUMMARY:회의", "DTSTART:20261201T010000Z", "DTEND:20261201T020000Z"))
    assert content_hash(as_local.event) == content_hash(as_utc.event)
