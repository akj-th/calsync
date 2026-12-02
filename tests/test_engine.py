"""동기화 전체 흐름 테스트: 가짜 네이버·구글 서버를 놓고 실제 요청을 주고받습니다.

네이버 캘린더 하나가 구글 캘린더 하나와 짝을 이룹니다(우리 가족 ↔ 가족, 내 캘린더 ↔ 네이버
내 캘린더, 네이버 예약 ↔ 네이버 예약). 따로 말이 없으면 '우리 가족' 쌍을 가지고 확인합니다.
"""

from datetime import datetime, timezone

import httpx
import pytest
from fakes import PASSWORD, TOKEN, USER, FakeGoogle, FakeNaver, ics

from calsync.config import SyncSettings
from calsync.dav import DavClient
from calsync.engine import SyncError, google_calendar_name, sync_all
from calsync.google_api import GoogleCalendar
from calsync.google_convert import google_to_event
from calsync.ics_convert import parse_ics
from calsync.ids import LINK_PROPERTY, google_id_for_uid, resource_key
from calsync.model import content_hash
from calsync.naver import Naver
from calsync.planner import Pair
from calsync.state import FileStateStore

ALL_DAY = "DTSTART;VALUE=DATE:20261224\r\nDTEND;VALUE=DATE:20261227"
WEEKLY = (
    "DTSTART;TZID=Asia/Seoul:20261201T100000\r\nDTEND;TZID=Asia/Seoul:20261201T110000\r\n"
    "RRULE:FREQ=WEEKLY;BYDAY=TU\r\nEXDATE;TZID=Asia/Seoul:20261208T100000"
)
LATER = "20261215T000000Z"  # 가짜 구글의 시계(2026-12-01)보다 나중


class World:
    def __init__(self, tmp_path, direction: str = "both") -> None:
        self.naver = FakeNaver()
        self.family = self.naver.add_calendar("fam", "우리 가족", shared=True)
        self.mine = self.naver.add_calendar("me", "내 캘린더")
        self.booking = self.naver.add_calendar("book", "네이버 예약", shared=True, write=False)
        self.naver.add_calendar("todo", "내 할 일", kind="VTODO")
        self.google = FakeGoogle()
        self.g_family = self.google.calendar_id
        self.g_mine = self.google.add_calendar("mine@group.calendar.google.com", "네이버 내 캘린더")
        self.g_booking = self.google.add_calendar("booking@group.calendar.google.com", "네이버 예약")
        self.mapping = {"fam": self.g_family, "me": self.g_mine, "book": self.g_booking}
        self.store = FileStateStore(tmp_path / "state.json")
        self.settings = SyncSettings(direction=direction)
        self.outcomes = []
        self.output = ""

    def sync(self, *, details: bool = True, **options):
        """모든 쌍을 동기화하고 '우리 가족' 쌍의 결과를 돌려줍니다(전체는 self.outcomes)."""
        lines: list[str] = []
        with DavClient("https://caldav.example", USER, PASSWORD, transport=self.naver.transport()) as dav:
            self.outcomes = sync_all(
                Naver(dav, USER),
                lambda calendar_id: GoogleCalendar(
                    TOKEN, calendar_id, transport=self.google.transport(), sleep=lambda s: None
                ),
                self.store,
                self.settings,
                self.mapping,
                say=lines.append,
                details=details,
                now=lambda: datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc),
                **options,
            )
        self.output = "\n".join(lines)
        return self.outcomes[0]

    @property
    def all_ok(self) -> bool:
        return all(outcome.ok for outcome in self.outcomes)

    def settle(self) -> None:
        """한 번 동기화한 뒤, 양쪽 서버의 요청 기록을 비웁니다."""
        self.sync()
        assert self.all_ok, self.output
        self.naver.log.clear()
        self.google.log.clear()

    def google_event(self, event_id: str, calendar: str | None = None):
        book = self.google.books[calendar or self.g_family]
        extras = [e for e in book.values() if e.get("recurringEventId") == event_id]
        return google_to_event(book[event_id], extras)

    def naver_event(self, path: str):
        return parse_ics(self.naver.text(path)).event

    def state(self, calendar: str | None = None):
        return self.store.section(calendar or self.g_family).load()

    def pairs(self, calendar: str | None = None):
        return self.state(calendar).pairs


@pytest.fixture
def world(tmp_path) -> World:
    return World(tmp_path)


# ---------------------------------------------------------------- 첫 동기화


def test_each_naver_calendar_goes_to_its_own_google_calendar(world):
    a = world.naver.store(world.family, ics("a@naver", "가족 저녁"))
    b = world.naver.store(world.mine, ics("b@naver", "여행", ALL_DAY))
    c = world.naver.store(world.booking, ics("c@naver", "미용실", WEEKLY))

    world.sync()

    assert world.all_ok and [len(o.done) for o in world.outcomes] == [1, 1, 1]
    for path, uid, calendar in (
        (a, "a@naver", world.g_family),
        (b, "b@naver", world.g_mine),
        (c, "c@naver", world.g_booking),
    ):
        event_id = google_id_for_uid(uid)
        live = world.google.live(calendar)
        assert set(live) == {event_id}  # 다른 캘린더의 일정은 섞이지 않음
        assert content_hash(world.google_event(event_id, calendar)) == content_hash(world.naver_event(path))
        assert live[event_id]["extendedProperties"]["private"][LINK_PROPERTY] == uid
        assert set(world.pairs(calendar)) == {uid}
    assert world.google.live(world.g_mine)[google_id_for_uid("b@naver")]["start"] == {"date": "2026-12-24"}
    assert world.google.live(world.g_booking)[google_id_for_uid("c@naver")]["recurrence"] == [
        "RRULE:FREQ=WEEKLY;BYDAY=TU",
        "EXDATE;TZID=Asia/Seoul:20261208T100000",
    ]
    assert world.naver.writes() == []  # 네이버는 읽기만 함


def test_second_run_changes_nothing_and_only_asks_google_for_changes(world):
    world.naver.store(world.family, ics("a@naver"))
    world.naver.store(world.mine, ics("b@naver", "여행", ALL_DAY))
    world.settle()

    world.sync()

    assert world.all_ok and all(o.plan.is_empty for o in world.outcomes)
    assert world.naver.writes() == [] and world.google.writes() == []
    assert len(world.google.log) == 3  # 캘린더마다 '지난번 이후 바뀐 것'만 한 번씩 물어봄
    assert world.output.count("빠른 확인") == 3

    # 아무 일도 없었으면 기록 파일도 그대로입니다(자동 실행이 매번 저장하지 않게).
    before = world.store.path.read_bytes()
    world.google.user_create(calendar=world.g_booking, summary="잠깐 생겼다가")
    world.google.rev += 5  # 구글이 주는 토큰은 아무 변화가 없어도 매번 달라질 수 있음
    world.google.books[world.g_booking].clear()
    world.sync()
    assert world.store.path.read_bytes() == before


def test_dry_run_touches_nothing(world, tmp_path):
    world.naver.store(world.family, ics("a@naver", "가족 저녁"))
    world.google.user_create(summary="구글에서 만든 일정")

    outcome = world.sync(dry_run=True)

    assert outcome.dry_run and outcome.plan.counts() == {"google.create": 1, "naver.create": 1}
    assert world.naver.writes() == [] and world.google.writes() == []
    assert not (tmp_path / "state.json").exists()
    assert "구글 추가: 2026-12-01 10:00 가족 저녁" in world.output
    assert "네이버 추가: 2026-12-05 09:00 구글에서 만든 일정" in world.output
    assert "아무것도 바뀌지 않았습니다" in world.output


def test_quiet_output_has_no_titles_or_calendar_names(world):
    world.naver.store(world.family, ics("a@naver", "비밀 약속"))
    world.sync(details=False)
    assert "비밀 약속" not in world.output and "우리 가족" not in world.output
    assert "구글에 추가 1건" in world.output and "■ 캘린더 1/3" in world.output


# ---------------------------------------------------------------- 네이버 → 구글


def test_naver_edit_and_delete_reach_google(world):
    path = world.naver.store(world.family, ics("a@naver", "가족 저녁"))
    other = world.naver.store(world.family, ics("b@naver", "남는 일정"))
    world.settle()
    event_id = google_id_for_uid("a@naver")

    world.naver.store(world.family, ics("a@naver", "가족 저녁(장소 변경)", modified=LATER))
    assert world.sync().ok
    assert world.google.events[event_id]["summary"] == "가족 저녁(장소 변경)"

    world.naver.remove(path)
    assert world.sync().ok
    assert set(world.google.live()) == {google_id_for_uid("b@naver")}
    assert set(world.pairs()) == {"b@naver"}
    assert other in world.naver.items


def test_unreadable_naver_event_is_skipped_and_the_rest_continue(world):
    world.naver.store(world.family, ics("ok@naver", "정상"))
    world.naver.store(world.family, ics("lunar@naver", "음력 생일", "DTSTART;VALUE=DATE:20261201\r\nRRULE:FREQ=LUNAR"))

    outcome = world.sync()

    assert outcome.ok and len(outcome.done) == 1
    assert [p.message for p in outcome.plan.problems] == ["반복 규칙(RRULE)을 해석할 수 없습니다"]
    assert set(world.google.live()) == {google_id_for_uid("ok@naver")}
    assert "건너뜀 1건(네이버)" in world.output


def test_recurring_event_with_one_changed_occurrence(world):
    # 네이버가 저장하는 모양 그대로: 따로 고친 12/15 회차가 본체의 EXDATE 에도 들어 있습니다.
    changed = (
        WEEKLY + "\r\nEXDATE;TZID=Asia/Seoul:20261215T100000"
        "\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nUID:w@naver\r\nDTSTAMP:20261101T000000Z\r\n"
        "RECURRENCE-ID;TZID=Asia/Seoul:20261215T100000\r\nSUMMARY:이번 주만 오후\r\n"
        "DTSTART;TZID=Asia/Seoul:20261215T150000\r\nDTEND;TZID=Asia/Seoul:20261215T160000"
    )
    path = world.naver.store(world.family, ics("w@naver", "주간 모임", changed))
    world.settle()

    event_id = google_id_for_uid("w@naver")
    exception = world.google.events[f"{event_id}_20261215T010000Z"]
    assert exception["summary"] == "이번 주만 오후"
    assert exception["start"]["dateTime"] == "2026-12-15T15:00:00+09:00"
    # 따로 고친 회차는 '빠지는 회차'로 구글에 넘기지 않습니다(넘기면 구글이 그 회차를 없앱니다).
    assert world.google.events[event_id]["recurrence"] == [
        "RRULE:FREQ=WEEKLY;BYDAY=TU",
        "EXDATE;TZID=Asia/Seoul:20261208T100000",
    ]
    assert content_hash(world.google_event(event_id)) == content_hash(world.naver_event(path))

    # 네이버에서 그 회차 수정을 없애면 구글의 회차도 원래 모습으로 돌아갑니다.
    world.naver.store(world.family, ics("w@naver", "주간 모임", WEEKLY, modified=LATER))
    assert world.sync().ok
    assert world.google_event(event_id).overrides == ()
    world.naver.log.clear(), world.google.log.clear()
    assert world.sync().plan.is_empty and world.google.writes() == []


# ---------------------------------------------------------------- 구글 → 네이버


def test_google_event_is_created_in_the_paired_naver_calendar(world):
    world.settle()
    in_family = world.google.user_create(summary="치과", location="강남")
    in_mine = world.google.user_create(calendar=world.g_mine, summary="운동")

    world.sync()
    assert world.all_ok

    path = f"{world.family}{in_family}@google.com.ics"
    assert world.naver.paths(world.family) == [path]
    assert world.naver.paths(world.mine) == [f"{world.mine}{in_mine}@google.com.ics"]
    stored = parse_ics(world.naver.text(path))
    assert (stored.uid, stored.google_id) == (f"{in_family}@google.com", in_family)
    assert (stored.event.core.summary, stored.event.core.location) == ("치과", "강남")
    world.naver.log.clear(), world.google.log.clear()
    assert world.sync().plan.is_empty and world.naver.writes() == []


def test_google_edit_keeps_naver_only_properties(world):
    path = world.naver.store(world.family, ics("a@naver", "가족 저녁", extra="X-NAVER-STICKER:42"))
    world.settle()

    world.google.user_edit(google_id_for_uid("a@naver"), summary="가족 저녁(구글에서 수정)")
    assert world.sync().ok

    text = world.naver.text(path)
    assert "SUMMARY:가족 저녁(구글에서 수정)" in text
    assert "X-NAVER-STICKER:42" in text and "UID:a@naver" in text
    assert world.naver.paths(world.family) == [path]  # 새 일정이 생기지 않음


def test_google_delete_removes_naver_copy_and_it_never_comes_back(world):
    path = world.naver.store(world.family, ics("a@naver"))
    world.settle()

    world.google.user_delete(google_id_for_uid("a@naver"))
    assert world.sync().ok
    assert path not in world.naver.items and world.pairs() == {}

    assert world.sync().plan.is_empty  # 되살아나지 않음
    assert world.google.live() == {} and world.naver.items == {}


def test_one_occurrence_changed_or_deleted_in_google_reaches_naver(world):
    path = world.naver.store(world.family, ics("w@naver", "주간 모임", WEEKLY))
    world.settle()
    event_id = google_id_for_uid("w@naver")

    world.google.user_create(  # 12/15 회차만 시간을 옮김
        id=f"{event_id}_20261215T010000Z",
        recurringEventId=event_id,
        summary="주간 모임",
        originalStartTime={"dateTime": "2026-12-15T10:00:00+09:00", "timeZone": "Asia/Seoul"},
        start={"dateTime": "2026-12-15T13:00:00+09:00", "timeZone": "Asia/Seoul"},
        end={"dateTime": "2026-12-15T14:00:00+09:00", "timeZone": "Asia/Seoul"},
    )
    world.google.user_create(  # 12/22 회차만 삭제
        id=f"{event_id}_20261222T010000Z",
        recurringEventId=event_id,
        status="cancelled",
        originalStartTime={"dateTime": "2026-12-22T10:00:00+09:00", "timeZone": "Asia/Seoul"},
    )
    assert world.sync().ok

    stored = world.naver_event(path)
    assert [o.core.start.hour for o in stored.overrides] == [13]
    assert [d.day for d in stored.exdates] == [8, 22]
    assert world.sync().plan.is_empty


# ---------------------------------------------------------------- 충돌


def test_both_sides_edited_later_edit_wins(world):
    path = world.naver.store(world.family, ics("a@naver", "원래 제목"))
    world.settle()
    event_id = google_id_for_uid("a@naver")

    world.naver.store(world.family, ics("a@naver", "네이버에서 수정", modified="20261101T000000Z"))
    world.google.user_edit(event_id, summary="구글에서 수정")  # 더 나중
    outcome = world.sync()

    assert outcome.ok and len(outcome.plan.conflicts) == 1
    assert world.naver_event(path).core.summary == "구글에서 수정"
    [note] = world.state().conflicts
    assert note["kept"] == "google" and note["lost"]["summary"] == "네이버에서 수정"

    world.google.user_edit(event_id, summary="구글에서 또 수정")
    world.naver.store(world.family, ics("a@naver", "네이버가 더 나중", modified=LATER))
    assert world.sync().ok
    assert world.google.events[event_id]["summary"] == "네이버가 더 나중"


def test_event_changed_in_naver_while_we_were_writing_is_not_overwritten(world):
    path = world.naver.store(world.family, ics("a@naver", "원래 제목"))
    world.settle()
    world.google.user_edit(google_id_for_uid("a@naver"), summary="구글에서 수정")

    def spouse_edits_first(request: httpx.Request):
        if request.method == "PUT":
            world.naver.fail = None
            world.naver.store(world.family, ics("a@naver", "배우자가 방금 수정", modified=LATER))
        return None

    world.naver.fail = spouse_edits_first
    outcome = world.sync()

    assert not outcome.ok and "덮어쓰지 않았습니다" in outcome.failed[0][1]
    assert world.naver_event(path).core.summary == "배우자가 방금 수정"

    assert world.sync().ok  # 다음 실행에서 충돌로 다시 판단: 더 나중인 네이버 쪽이 남음
    assert world.google.events[google_id_for_uid("a@naver")]["summary"] == "배우자가 방금 수정"


def test_failed_write_is_retried_on_the_next_run(world):
    world.naver.store(world.family, ics("a@naver", "가족 저녁"))
    world.google.fail = lambda request: (
        httpx.Response(500, json={"error": {"message": "backend"}}) if request.method == "POST" else None
    )
    outcome = world.sync()
    assert not outcome.ok and len(outcome.failed) == 1 and world.google.live() == {}

    world.google.fail = None
    assert world.sync().ok
    assert set(world.google.live()) == {google_id_for_uid("a@naver")}


def test_one_broken_calendar_does_not_stop_the_others(world):
    world.naver.store(world.family, ics("a@naver"))
    world.naver.store(world.booking, ics("c@naver"))
    del world.google.calendars[world.g_mine]  # 사용자가 구글에서 그 캘린더를 지워 버린 경우

    world.sync()

    family, mine, booking = world.outcomes
    assert family.ok and booking.ok and len(booking.done) == 1
    assert not mine.ok and "HTTP 404" in mine.error
    assert "진행하지 못했습니다" in world.output


# ---------------------------------------------------------------- 안전장치


def test_one_way_mode_does_not_send_google_changes_to_naver(tmp_path):
    world = World(tmp_path, direction="naver_to_google")
    path = world.naver.store(world.family, ics("a@naver", "가족 저녁"))
    world.settle()

    world.google.user_create(summary="구글에서 만든 일정")
    world.google.user_edit(google_id_for_uid("a@naver"), summary="구글에서 수정")
    outcome = world.sync()

    assert outcome.ok and len(outcome.plan.suppressed) == 2
    assert world.naver.writes() == []
    assert world.naver_event(path).core.summary == "가족 저녁"
    assert "보류 2건" in world.output

    # 양방향으로 바꾸면 보류됐던 변경이 그때 네이버로 넘어갑니다.
    world.settings = SyncSettings(direction="both")
    assert world.sync().ok
    assert world.naver_event(path).core.summary == "구글에서 수정"
    assert len(world.naver.paths(world.family)) == 2


def test_read_only_naver_calendar_is_never_written(world):
    path = world.naver.store(world.booking, ics("r@naver", "식당 예약"))
    world.settle()
    event_id = google_id_for_uid("r@naver")

    world.google.user_edit(event_id, calendar=world.g_booking, summary="구글에서 고친 예약")
    world.google.user_create(calendar=world.g_booking, summary="구글에서 예약 캘린더에 만든 일정")
    world.sync()
    assert world.all_ok and world.naver.writes() == []
    assert world.naver_event(path).core.summary == "식당 예약"
    assert "읽기 전용 캘린더" in world.output

    world.google.user_delete(event_id, calendar=world.g_booking)
    world.sync()
    assert world.all_ok and world.naver.writes() == []
    assert path in world.naver.items


def test_mass_deletion_is_blocked_until_allowed(world):
    for index in range(12):
        world.naver.store(world.family, ics(f"e{index}@naver", f"일정 {index}"))
    world.settle()

    world.naver.items.clear()  # 네이버 캘린더가 통째로 비어 보이는 상황
    outcome = world.sync()
    assert not outcome.ok and "12건" in outcome.plan.blocked
    assert len(world.google.live()) == 12 and world.google.writes() == []

    assert world.sync(allow_deletes=True).ok
    assert world.google.live() == {}


def test_lost_state_file_does_not_duplicate_anything(world, tmp_path):
    world.naver.store(world.family, ics("a@naver", "네이버 일정"))
    world.settle()
    world.google.user_create(summary="구글 일정")
    world.settle()
    assert len(world.naver.items) == 2 and len(world.google.live()) == 2

    (tmp_path / "state.json").unlink()
    outcome = world.sync()

    assert outcome.ok and outcome.plan.actions == []
    assert world.naver.writes() == [] and world.google.writes() == []
    assert len(world.pairs()) == 2


def test_identical_events_are_linked_and_later_edits_keep_the_naver_uid(world):
    # 같은 일정이 양쪽에 따로 들어 있던 경우(UID 는 서로 다름)
    path = world.naver.store(world.family, ics("old@naver", "결혼기념일", ALL_DAY))
    event_id = world.google.user_create(
        summary="결혼기념일", start={"date": "2026-12-24"}, end={"date": "2026-12-27"}
    )
    outcome = world.sync()
    assert outcome.ok and outcome.plan.actions == [] and len(world.pairs()) == 1

    world.google.user_edit(event_id, summary="결혼기념일 여행")
    assert world.sync().ok
    assert world.naver.paths(world.family) == [path]  # 네이버에 일정이 하나 더 생기지 않음
    assert "UID:old@naver" in world.naver.text(path)
    assert world.naver_event(path).core.summary == "결혼기념일 여행"


# ---------------------------------------------------------------- 캘린더 연결


def test_events_of_other_naver_calendars_are_moved_out_of_a_google_calendar(world):
    # 예전 방식(구글 캘린더 하나에 모두 모으기)으로 동기화해 둔 상태에서 넘어오는 경우:
    # '가족' 구글 캘린더에 '내 캘린더'의 일정 사본과 그 기록이 남아 있습니다.
    kept = world.naver.store(world.family, ics("a@naver", "가족 저녁"))
    stray_paths = [world.naver.store(world.mine, ics(f"m{i}@naver", f"개인 {i}")) for i in range(12)]
    world.settle()
    state = world.state()
    for index, path in enumerate(stray_paths):
        uid = f"m{index}@naver"
        copy = world.google.user_create(id=google_id_for_uid(uid), summary=f"개인 {index}")
        state.pairs[uid] = Pair(uid, resource_key(path), '"old"', copy, '"old"', "old-hash")
    world.store.section(world.g_family).save(state)
    world.naver.log.clear()
    assert len(world.google.live()) == 13

    blocked = world.sync()  # 한꺼번에 12건을 지우는 일이라 안전장치가 먼저 막음
    assert not blocked.ok and "12건" in blocked.plan.blocked and len(world.google.live()) == 13

    outcome = world.sync(allow_deletes=True)

    assert outcome.ok and world.all_ok
    assert set(world.google.live()) == {google_id_for_uid("a@naver")}  # 가족 일정만 남음
    assert len(world.google.live(world.g_mine)) == 12  # 개인 일정은 제 캘린더에 그대로
    assert set(world.pairs()) == {"a@naver"}
    assert world.naver.writes() == [] and kept in world.naver.items  # 네이버 원본은 건드리지 않음
    assert world.sync().plan.is_empty


def test_calendar_left_out_of_settings_is_not_touched(world):
    world.naver.store(world.family, ics("a@naver", "가족"))
    world.naver.store(world.mine, ics("b@naver", "개인"))
    world.settle()

    world.settings = SyncSettings(direction="both", calendars=("우리 가족",))
    world.naver.store(world.mine, ics("c@naver", "동기화하지 않는 캘린더의 새 일정"))
    world.sync()

    assert len(world.outcomes) == 1 and world.all_ok
    assert len(world.google.live(world.g_mine)) == 1 and world.google.writes() == []


def test_naver_calendar_without_a_google_partner_is_reported(world):
    world.naver.store(world.family, ics("a@naver"))
    del world.mapping["me"]
    world.sync()
    assert len(world.outcomes) == 2 and world.all_ok
    assert "짝이 아직 없는 네이버 캘린더 1개" in world.output and "calsync auth" in world.output


def test_settings_problems_are_explained(world):
    world.settings = SyncSettings(calendars=("없는 캘린더",))
    with pytest.raises(SyncError, match="찾을 수 없는 이름") as caught:
        world.sync()
    assert "없는 캘린더" in caught.value.detail and "우리 가족" in caught.value.detail
    assert "우리 가족" not in str(caught.value)  # 이름은 공개 기록에 남지 않는 쪽에만

    world.settings = SyncSettings()
    world.mapping = {}
    with pytest.raises(SyncError, match="calsync auth"):
        world.sync()


def test_new_google_calendars_are_named_after_the_naver_calendar():
    assert google_calendar_name("우리 가족") == "우리 가족"
    assert google_calendar_name("네이버 예약") == "네이버 예약"
    # 구글 화면의 목록 제목과 똑같은 이름만 구분할 수 있게 바꿉니다.
    assert google_calendar_name("내 캘린더") == "네이버 내 캘린더"
