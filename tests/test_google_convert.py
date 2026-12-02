"""구글 이벤트(JSON) ↔ 공통 모델 변환 테스트."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from calsync.google_convert import (
    event_to_google,
    google_modified,
    google_to_event,
    override_bodies,
)
from calsync.ics_convert import build_ics, parse_ics
from calsync.ids import LINK_PROPERTY, google_id_for_uid, naver_resource_name, uid_for_google_item
from calsync.model import ConversionError, Core, Override, content_hash, make_event

SEOUL = ZoneInfo("Asia/Seoul")


def seoul(*args: int) -> datetime:
    return datetime(*args, tzinfo=SEOUL)


def timed_item(**extra) -> dict:
    item = {
        "id": "abc123def",
        "status": "confirmed",
        "summary": "가족 저녁",
        "description": "첫 줄\r\n둘째 줄",
        "location": "서울",
        "start": {"dateTime": "2026-12-01T18:30:00+09:00", "timeZone": "Asia/Seoul"},
        "end": {"dateTime": "2026-12-01T20:00:00+09:00", "timeZone": "Asia/Seoul"},
        "updated": "2026-11-20T03:15:00.123Z",
    }
    item.update(extra)
    return item


# ---------------------------------------------------------------- 읽기


def test_timed_item():
    core = google_to_event(timed_item()).core
    assert core.summary == "가족 저녁"
    assert core.description == "첫 줄\n둘째 줄"
    assert core.start == seoul(2026, 12, 1, 18, 30)
    assert core.end == seoul(2026, 12, 1, 20, 0)
    assert core.tzid == "Asia/Seoul"


def test_all_day_item():
    core = google_to_event(
        {"id": "x1y2z3", "start": {"date": "2026-12-24"}, "end": {"date": "2026-12-27"}}
    ).core
    assert core.all_day
    assert (core.start, core.end) == (date(2026, 12, 24), date(2026, 12, 27))
    assert core.summary == ""  # 제목 없는 일정도 허용


def test_offset_without_timezone_name_uses_default_timezone():
    item = timed_item(
        start={"dateTime": "2026-12-01T09:30:00Z"}, end={"dateTime": "2026-12-01T11:00:00Z"}
    )
    core = google_to_event(item).core
    assert core.tzid == "Asia/Seoul"
    assert core.start == seoul(2026, 12, 1, 18, 30)


def test_recurrence_lines_and_exceptions():
    master = timed_item(
        recurrence=[
            "RRULE:FREQ=WEEKLY;UNTIL=20261231T145959Z;BYDAY=TU",
            "EXDATE;TZID=Asia/Seoul:20261222T183000",
        ]
    )
    cancelled = {
        "id": "abc123def_20261208T093000Z",
        "recurringEventId": "abc123def",
        "status": "cancelled",
        "originalStartTime": {"dateTime": "2026-12-08T18:30:00+09:00", "timeZone": "Asia/Seoul"},
    }
    moved = timed_item(
        id="abc123def_20261215T093000Z",
        recurringEventId="abc123def",
        summary="시간 바뀐 회차",
        originalStartTime={"dateTime": "2026-12-15T18:30:00+09:00", "timeZone": "Asia/Seoul"},
        start={"dateTime": "2026-12-15T20:00:00+09:00", "timeZone": "Asia/Seoul"},
        end={"dateTime": "2026-12-15T21:00:00+09:00", "timeZone": "Asia/Seoul"},
    )
    event = google_to_event(master, [cancelled, moved])

    assert event.rrules == ("FREQ=WEEKLY;BYDAY=TU;UNTIL=20261231T145959Z",)
    # 구글에서 '이 일정만 삭제'한 회차는 제외 날짜가 됩니다.
    assert event.exdates == (seoul(2026, 12, 8, 18, 30), seoul(2026, 12, 22, 18, 30))
    assert len(event.overrides) == 1
    assert event.overrides[0].original_start == seoul(2026, 12, 15, 18, 30)
    assert event.overrides[0].core.start == seoul(2026, 12, 15, 20, 0)


@pytest.mark.parametrize(
    "item",
    [
        timed_item(eventType="birthday"),
        timed_item(recurringEventId="parent"),  # 원본 없이 회차만
        timed_item(start={}),
        timed_item(start={"dateTime": "언제였더라"}),
        timed_item(start={"date": "2026-12-01"}),  # 시작은 종일, 종료는 시간
        timed_item(recurrence=["RRULE:FREQ=SOMETIMES"]),
    ],
)
def test_unconvertible_items_raise_conversion_error(item):
    with pytest.raises(ConversionError):
        google_to_event(item)


def test_modified_time():
    assert google_modified(timed_item()) == datetime(2026, 11, 20, 3, 15, 0, 123000, tzinfo=timezone.utc)
    assert google_modified({}) is None
    assert google_modified({"updated": "모름"}) is None


# ---------------------------------------------------------------- 쓰기


def weekly_event():
    core = Core(
        summary="주간 모임",
        start=seoul(2026, 12, 1, 10),
        end=seoul(2026, 12, 1, 11),
        tzid="Asia/Seoul",
        description="메모",
        location="서울",
    )
    return make_event(
        core,
        rrules=["FREQ=WEEKLY;BYDAY=TU;UNTIL=20261231T145959Z"],
        exdates=[seoul(2026, 12, 15, 10), seoul(2026, 12, 8, 10)],
    )


def test_timed_body():
    body = event_to_google(weekly_event(), naver_uid="n-1@naver.com")
    assert body["summary"] == "주간 모임"
    assert body["start"] == {
        "dateTime": "2026-12-01T10:00:00+09:00",
        "timeZone": "Asia/Seoul",
        "date": None,
    }
    assert body["recurrence"] == [
        "RRULE:FREQ=WEEKLY;BYDAY=TU;UNTIL=20261231T145959Z",
        "EXDATE;TZID=Asia/Seoul:20261208T100000,20261215T100000",
    ]
    assert body["extendedProperties"] == {"private": {LINK_PROPERTY: "n-1@naver.com"}}
    assert "reminders" not in body  # 알림은 구글 쪽 설정을 그대로 둡니다


def test_all_day_body_clears_time_fields():
    event = make_event(
        Core(summary="여행", start=date(2026, 12, 24), end=date(2026, 12, 27)),
        rrules=["FREQ=YEARLY"],
        exdates=[date(2027, 12, 24)],
    )
    body = event_to_google(event)
    assert body["start"] == {"date": "2026-12-24", "dateTime": None, "timeZone": None}
    assert body["end"]["date"] == "2026-12-27"
    assert body["recurrence"] == ["RRULE:FREQ=YEARLY", "EXDATE;VALUE=DATE:20271224"]
    assert body["description"] == "" and body["location"] == ""  # 비운 항목도 명시
    assert "extendedProperties" not in body


def test_event_survives_a_round_trip_through_google():
    for event in (
        weekly_event(),
        make_event(Core(summary="여행", start=date(2026, 12, 24), end=date(2026, 12, 27))),
    ):
        assert google_to_event(event_to_google(event)) == event


def test_override_bodies():
    changed = Core(
        summary="시간 바뀐 회차",
        start=seoul(2026, 12, 8, 14),
        end=seoul(2026, 12, 8, 15),
        tzid="Asia/Seoul",
    )
    event = make_event(
        weekly_event().core,
        rrules=["FREQ=WEEKLY"],
        overrides=[Override(seoul(2026, 12, 8, 10), changed)],
    )
    [(original, body)] = override_bodies(event)
    assert original["dateTime"] == "2026-12-08T10:00:00+09:00"
    assert body["summary"] == "시간 바뀐 회차"
    assert body["start"]["dateTime"] == "2026-12-08T14:00:00+09:00"


# ---------------------------------------------------------------- 양쪽을 오가는 변환


NAVER_ICS = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//NAVER//KO\r\nBEGIN:VEVENT\r\n"
    "UID:n-1@naver.com\r\nDTSTAMP:20261101T000000Z\r\nSUMMARY:주간 모임\r\n"
    "DESCRIPTION:메모\r\nLOCATION:서울\r\n"
    "DTSTART;TZID=Asia/Seoul:20261201T100000\r\nDTEND;TZID=Asia/Seoul:20261201T110000\r\n"
    "RRULE:FREQ=WEEKLY;UNTIL=20261231T145959Z;BYDAY=TU\r\n"
    "EXDATE;TZID=Asia/Seoul:20261208T100000\r\nEXDATE;TZID=Asia/Seoul:20261215T100000\r\n"
    "END:VEVENT\r\nEND:VCALENDAR\r\n"
)


def test_naver_to_google_to_naver_keeps_content():
    from_naver = parse_ics(NAVER_ICS)
    in_google = google_to_event(event_to_google(from_naver.event, naver_uid=from_naver.uid))
    back_in_naver = parse_ics(build_ics(in_google, from_naver.uid, base_ics=NAVER_ICS))

    assert content_hash(in_google) == content_hash(from_naver.event)
    assert content_hash(back_in_naver.event) == content_hash(from_naver.event)
    assert from_naver.event == weekly_event()


# ---------------------------------------------------------------- ID 대응


def test_google_id_is_derived_from_naver_uid():
    first = google_id_for_uid("n-1@naver.com")
    assert first == google_id_for_uid("n-1@naver.com")  # 항상 같은 값 → 중복 생성 불가
    assert first != google_id_for_uid("n-2@naver.com")
    assert first.startswith("cs") and set(first) <= set("abcdefghijklmnopqrstuv0123456789")


def test_google_origin_event_keeps_its_own_id():
    item = {"id": "abc123def", "iCalUID": "abc123def@google.com"}
    uid = uid_for_google_item(item)
    assert uid == "abc123def@google.com"
    assert google_id_for_uid(uid) == "abc123def"


def test_naver_origin_event_is_found_through_link_property():
    uid = "n-1@naver.com"
    item = {
        "id": google_id_for_uid(uid),
        "iCalUID": google_id_for_uid(uid) + "@google.com",
        "extendedProperties": {"private": {LINK_PROPERTY: uid}},
    }
    assert uid_for_google_item(item) == uid


def test_duplicated_google_event_is_treated_as_new():
    # 구글에서 일정을 복제하면 연결 정보가 따라올 수 있지만, ID 가 다르므로 새 일정입니다.
    copy = {
        "id": "copy99999",
        "iCalUID": "copy99999@google.com",
        "extendedProperties": {"private": {LINK_PROPERTY: "n-1@naver.com"}},
    }
    assert uid_for_google_item(copy) == "copy99999@google.com"


def test_naver_file_name_is_stable_and_safe():
    name = naver_resource_name("abc123def@google.com")
    assert name == naver_resource_name("abc123def@google.com")
    assert name.endswith(".ics") and "@" not in name


# ---------------------------------------------------------------- 따로 고친 회차와 EXDATE


def test_changed_occurrence_listed_as_excluded_by_naver_is_not_excluded_in_google():
    # 네이버는 한 회차를 따로 고치면 그 회차를 본체의 EXDATE 에도 적습니다(실제 계정으로 확인).
    # 이걸 그대로 구글에 넘기면 구글이 그 회차를 없애 버리므로, 변환할 때 걸러 냅니다.
    naver_ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//NAVER//KO\r\nBEGIN:VEVENT\r\n"
        "UID:w@naver.com\r\nDTSTAMP:20261101T000000Z\r\nSUMMARY:주간 모임\r\n"
        "DTSTART;TZID=Asia/Seoul:20000104T190000\r\nDTEND;TZID=Asia/Seoul:20000104T200000\r\n"
        "RRULE:FREQ=WEEKLY;COUNT=5\r\n"
        "EXDATE;TZID=Asia/Seoul:20000118T190000\r\n"  # 정말로 지운 회차
        "EXDATE;TZID=Asia/Seoul:20000111T190000\r\n"  # 따로 고친 회차(네이버가 덧붙인 줄)
        "END:VEVENT\r\nBEGIN:VEVENT\r\n"
        "UID:w@naver.com\r\nDTSTAMP:20261101T000000Z\r\nSUMMARY:이 회차만 변경\r\n"
        "RECURRENCE-ID;TZID=Asia/Seoul:20000111T190000\r\n"
        "DTSTART;TZID=Asia/Seoul:20000111T200000\r\nDTEND;TZID=Asia/Seoul:20000111T210000\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    event = parse_ics(naver_ics).event

    assert [w.day for w in event.exdates] == [18]
    assert [(o.original_start.day, o.core.start.hour) for o in event.overrides] == [(11, 20)]
    assert event_to_google(event)["recurrence"] == [
        "RRULE:FREQ=WEEKLY;COUNT=5",
        "EXDATE;TZID=Asia/Seoul:20000118T190000",
    ]
    # 구글에서 읽은 같은 일정(고친 회차 1개, 지운 회차 1개)과 내용이 같다고 판단해야 합니다.
    master = {
        "id": "abc123def",
        "summary": "주간 모임",
        "start": {"dateTime": "2000-01-04T19:00:00+09:00", "timeZone": "Asia/Seoul"},
        "end": {"dateTime": "2000-01-04T20:00:00+09:00", "timeZone": "Asia/Seoul"},
        "recurrence": ["RRULE:FREQ=WEEKLY;COUNT=5"],
    }
    changed = {
        "id": "abc123def_20000111T100000Z",
        "recurringEventId": "abc123def",
        "summary": "이 회차만 변경",
        "originalStartTime": {"dateTime": "2000-01-11T19:00:00+09:00", "timeZone": "Asia/Seoul"},
        "start": {"dateTime": "2000-01-11T20:00:00+09:00", "timeZone": "Asia/Seoul"},
        "end": {"dateTime": "2000-01-11T21:00:00+09:00", "timeZone": "Asia/Seoul"},
    }
    cancelled = {
        "id": "abc123def_20000118T100000Z",
        "recurringEventId": "abc123def",
        "status": "cancelled",
        "originalStartTime": {"dateTime": "2000-01-18T19:00:00+09:00", "timeZone": "Asia/Seoul"},
    }
    assert content_hash(google_to_event(master, [changed, cancelled])) == content_hash(event)
