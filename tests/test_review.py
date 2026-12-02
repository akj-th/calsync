"""일정 목록 화면(골라서 지우기) 테스트."""

import threading
from datetime import datetime, timezone

import httpx
import pytest
from fakes import PASSWORD, TOKEN, USER, ics
from test_engine import ALL_DAY, WEEKLY, World

from calsync.dav import DavClient
from calsync.google_api import GoogleCalendar
from calsync.ids import google_id_for_uid
from calsync.naver import Naver
from calsync.review import Review, make_server


@pytest.fixture
def desk(tmp_path):
    """동기화가 끝난 상태의 캘린더들과, 그 위에 연 목록 화면."""
    world = World(tmp_path)
    world.naver.store(world.family, ics("a@naver", "가족 저녁", extra="LOCATION:집"))
    world.naver.store(world.family, ics("w@naver", "주간 모임", WEEKLY))
    world.naver.store(world.mine, ics("b@naver", "여행", ALL_DAY))
    world.naver.store(world.mine, ics("a-copy@naver", "가족 저녁"))  # 다른 캘린더에 같은 일정
    world.naver.store(world.booking, ics("r@naver", "식당 예약"))
    world.settle()
    with DavClient("https://caldav.example", USER, PASSWORD, transport=world.naver.transport()) as dav:
        review = Review(
            Naver(dav, USER),
            lambda calendar_id: GoogleCalendar(
                TOKEN, calendar_id, transport=world.google.transport(), sleep=lambda s: None
            ),
            world.store,
            world.settings,
            world.mapping,
            trash_dir=tmp_path / "trash",
            now=lambda: datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc),
        )
        review.load()
        yield world, review


def find(review, title, calendar_name):
    names = [c.name for c in review.calendars]
    return next(r for r in review.rows if r["title"] == title and names[r["cal"]] == calendar_name)


def test_list_shows_every_event_with_readable_details(desk):
    world, review = desk
    data = review.payload()

    assert [(c["name"], c["count"], c["readonly"], c["shared"]) for c in data["calendars"]] == [
        ("우리 가족", 2, False, True),
        ("내 캘린더", 2, False, False),
        ("네이버 예약", 1, True, True),
    ]
    assert len(data["rows"]) == 5 and all("etag" not in row for row in data["rows"])
    assert [row["sort"] for row in data["rows"]] == sorted(row["sort"] for row in data["rows"])

    dinner = find(review, "가족 저녁", "우리 가족")
    assert (dinner["day"], dinner["time"], dinner["place"]) == ("2026-12-01 (화)", "10:00–11:00", "집")
    assert (find(review, "여행", "내 캘린더")["time"], find(review, "주간 모임", "우리 가족")["repeat"]) == ("3일간", "매주")
    # 제목·시작·끝이 같은 일정은 캘린더가 달라도 같은 묶음으로 표시됩니다.
    twin = find(review, "가족 저녁", "내 캘린더")
    assert dinner["copies"] == twin["copies"] == 2 and dinner["group"] == twin["group"]
    assert find(review, "여행", "내 캘린더")["copies"] == 1


def test_reloading_the_browser_window_shows_the_current_events(desk):
    world, review = desk
    world.naver.store(world.mine, ics("new@naver", "방금 생긴 일정"))  # 화면을 연 뒤에 생긴 일정

    review.refresh_if_stale(max_age=3600)  # 방금 읽은 목록은 다시 읽지 않음
    assert len(review.rows) == 5
    review.refresh_if_stale(max_age=0)  # 오래된 목록이면 네이버에서 다시 읽음
    assert len(review.rows) == 6 and find(review, "방금 생긴 일정", "내 캘린더")


def test_unreadable_event_is_still_listed_so_it_can_be_removed(desk):
    world, review = desk
    world.naver.store(world.family, ics("lunar@naver", "음력 생일", "DTSTART;VALUE=DATE:20261201\r\nRRULE:FREQ=LUNAR"))
    review.load()
    row = find(review, "음력 생일", "우리 가족")
    assert "읽을 수 없는 일정" in row["note"]


def test_deleting_removes_the_event_from_naver_google_and_the_record(desk, tmp_path):
    world, review = desk
    twin = find(review, "가족 저녁", "내 캘린더")
    weekly = find(review, "주간 모임", "우리 가족")
    original = world.naver.text(f"{world.mine}a-copy@naver.ics")

    result = review.delete([twin["id"], weekly["id"]])

    assert (result["deleted"], result["google_deleted"], result["failed"]) == (2, 2, 0)
    assert sorted(world.naver.items) == [
        f"{world.booking}r@naver.ics",
        f"{world.family}a@naver.ics",
        f"{world.mine}b@naver.ics",
    ]
    assert set(world.google.live(world.g_mine)) == {google_id_for_uid("b@naver")}
    assert set(world.google.live()) == {google_id_for_uid("a@naver")}
    assert set(world.pairs()) == {"a@naver"} and set(world.pairs(world.g_mine)) == {"b@naver"}
    assert len(review.rows) == 3  # 목록도 다시 읽음

    # 지운 일정의 원본이 그대로 보관됩니다.
    kept = list((tmp_path / "trash").glob("*/내_캘린더/*.ics"))
    assert len(kept) == 1 and kept[0].read_bytes().decode("utf-8") == original
    assert len(list((tmp_path / "trash").glob("*/우리_가족/*.ics"))) == 1
    assert "보관했습니다" in result["message"]

    world.sync()  # 그 뒤의 평소 동기화에서 되살아나지 않음
    assert world.all_ok and all(o.plan.is_empty for o in world.outcomes)


def test_many_deletions_are_not_stopped_by_the_bulk_delete_guard(desk):
    world, review = desk
    for index in range(15):
        world.naver.store(world.mine, ics(f"old{index}@naver", f"지난 일정 {index}"))
    world.settle()
    review.load()
    names = [c.name for c in review.calendars]
    old = [r["id"] for r in review.rows if r["title"].startswith("지난 일정") and names[r["cal"]] == "내 캘린더"]

    result = review.delete(old)

    assert (result["deleted"], result["google_deleted"]) == (15, 15)
    assert len(world.google.live(world.g_mine)) == 2


def test_event_edited_after_the_list_was_opened_is_kept(desk):
    world, review = desk
    row = find(review, "여행", "내 캘린더")
    world.naver.store(world.mine, ics("b@naver", "여행(일정 변경)", ALL_DAY))  # 그 사이 다른 기기에서 수정

    result = review.delete([row["id"]])

    assert (result["deleted"], result["changed"]) == (0, 1)
    assert f"{world.mine}b@naver.ics" in world.naver.items
    assert "바뀌어 지우지 않았습니다" in result["message"]


def test_read_only_calendar_and_unknown_ids_are_refused(desk):
    world, review = desk
    booked = find(review, "식당 예약", "네이버 예약")
    result = review.delete([booked["id"], "/caldav/tester/calendar/fam/nothing.ics"])
    assert (result["deleted"], result["refused"]) == (0, 1)
    assert len(world.naver.items) == 5 and world.naver.writes() == []


def test_page_only_works_with_its_secret_key(desk):
    world, review = desk
    server, url = make_server(review)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = url.split("/?k=")[0]
        key = url.split("k=")[1]
        with httpx.Client(timeout=10) as http:
            assert http.get(base + "/").status_code == 403  # 열쇠 없이는 열리지 않음
            assert http.get(base + "/api/events").status_code == 403
            assert http.post(base + "/api/delete", json={"ids": ["x"]}).status_code == 403
            # 다른 사이트 주소로 위장한 요청도 거절
            assert http.get(url, headers={"Host": "evil.example"}).status_code == 403

            page = http.get(url)
            assert page.status_code == 200 and key in page.text and "일정 정리" in page.text
            headers = {"X-Calsync-Token": key}
            listing = http.get(base + "/api/events", headers=headers).json()
            assert len(listing["rows"]) == 5

            target = next(r for r in listing["rows"] if r["title"] == "여행")
            started = http.post(base + "/api/delete", headers=headers, json={"ids": [target["id"]]})
            assert started.status_code == 202
            for _ in range(100):
                status = http.get(base + "/api/status", headers=headers).json()
                if status["state"] != "running":
                    break
                threading.Event().wait(0.05)
            assert status["state"] == "done" and status["deleted"] == 1
            assert len(http.get(base + "/api/events", headers=headers).json()["rows"]) == 4

            assert http.post(base + "/api/quit", headers=headers, json={}).status_code == 200
        thread.join(timeout=5)
        assert not thread.is_alive()
    finally:
        server.server_close()
