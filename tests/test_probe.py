"""연결 점검 도구 테스트. 실제 네이버 대신 메모리 안의 가짜 CalDAV 서버를 씁니다."""

import httpx
import pytest
from fakes import PASSWORD, USER, FakeNaver, ics

from calsync.config import NaverConfig
from calsync.dav import DavClient, DavError, parse_multistatus
from calsync.probe import ProbeFailed, run_probe

TITLE = "비공개 제목"


@pytest.fixture
def server() -> FakeNaver:
    naver = FakeNaver()
    family = naver.add_calendar("100", "우리 가족", shared=True)
    naver.add_calendar("200", "할 일", kind="VTODO")
    naver.store(family, ics("a", TITLE, "DTSTART;TZID=Asia/Seoul:20261201T100000\r\nDTEND;TZID=Asia/Seoul:20261201T110000\r\nRRULE:FREQ=WEEKLY;BYDAY=TU"))
    naver.store(family, ics("b", TITLE, "DTSTART;VALUE=DATE:20261224\r\nDTEND;VALUE=DATE:20261227"))
    naver.store(family, ics("c", TITLE, "DTSTART;VALUE=DATE:20261201\r\nRRULE:FREQ=LUNAR"))
    return naver


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("calsync.probe.time.sleep", lambda seconds: None)


def probe(server: FakeNaver, password: str = PASSWORD, **options):
    lines: list[str] = []
    report = run_probe(
        NaverConfig("https://caldav.example", USER, password),
        say=lines.append,
        transport=server.transport(),
        report_path=None,
        **options,
    )
    return report, "\n".join(lines)


def test_probe_finds_calendars_and_checks_conversion(server):
    report, output = probe(server)

    family, todo = report["calendars"]
    assert (family["name"], family["can_write"], family["shared"]) == ("우리 가족", True, True)
    assert family["has_ctag"] and "sync-collection" in family["reports"]
    assert family["item_count"] == 3
    assert family["sync_collection"] == {"ok": True, "items": 3, "token": True}

    analysis = family["analysis"]
    assert (analysis["downloaded"], analysis["converted"]) == (3, 2)
    assert analysis["roundtrip_ics_ok"] == 2 and analysis["roundtrip_google_ok"] == 2
    assert analysis["failures"] == {"반복 규칙(RRULE)을 해석할 수 없습니다": 1}
    assert analysis["start_styles"] == {"종일(DATE)": 2, "TZID=Asia/Seoul": 1}

    assert todo["shared"] is False and "skipped" in todo  # 할 일 캘린더는 건너뜀
    assert "write_test" not in report
    assert "우리 가족" in output and "변환 성공 2/3건" in output
    assert server.writes() == []  # 점검은 읽기만 합니다


def test_report_never_contains_event_titles(server):
    report, output = probe(server)
    assert TITLE not in str(report) and TITLE not in output


def test_write_test_cleans_up_after_itself(server):
    before = dict(server.items)
    report, output = probe(server, write_target="우리 가족")

    result = report["write_test"]
    assert result["create_status"] == 201 and result["located"] and result["stored_at_uid_path"]
    assert result["read_status"] == 200
    assert result["content_kept"] and result["uid_kept"] and result["custom_property_kept"]
    assert result["update_status"] == 200 and result["etag_changed_after_update"]
    assert result["stale_update_status"] == 412  # 그 사이 바뀐 일정은 덮어쓰지 않음
    assert result["cleaned_up"] is True
    assert server.items == before  # 테스트 일정이 남지 않음
    assert "테스트 일정 삭제(목록에서 사라졌는지 확인): 성공" in output


def test_write_test_notices_when_the_test_event_is_left_behind(server):
    # 서버가 삭제 요청에 '성공'이라고 답하고 실제로는 지우지 않는 경우.
    # (네이버는 없는 경로를 지워도 204 를 주므로, 응답 코드가 아니라 목록으로 확인해야 합니다.)
    server.fail = lambda request: httpx.Response(204) if request.method == "DELETE" else None
    report, output = probe(server, write_target="1")
    assert report["write_test"]["cleaned_up"] is False
    assert "직접 지워 주세요" in output


def test_write_test_accepts_calendar_number_and_rejects_unknown_name(server):
    report, _ = probe(server, write_target="1")
    assert report["write_test"]["calendar"] == "우리 가족"
    with pytest.raises(ProbeFailed, match="찾을 수 없습니다"):
        probe(server, write_target="없는 캘린더")
    with pytest.raises(ProbeFailed, match="찾을 수 없습니다"):
        probe(server, write_target="번호")  # 안내문의 '번호'를 그대로 입력한 경우


def test_wrong_password_explains_app_password(server):
    with pytest.raises(ProbeFailed, match="애플리케이션 비밀번호"):
        probe(server, password="login-password")


def test_sample_limits_downloads(server):
    report, _ = probe(server, sample=1)
    assert report["calendars"][0]["analysis"]["downloaded"] == 1


def test_redirect_keeps_the_request_method():
    seen: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/.well-known/caldav":
            return httpx.Response(302, headers={"Location": "/dav/"})
        return httpx.Response(207, text='<d:multistatus xmlns:d="DAV:"/>')

    with DavClient("https://caldav.example", "u", "p", transport=httpx.MockTransport(handle)) as client:
        client.propfind("/.well-known/caldav", ["d:displayname"])
    assert seen == [("PROPFIND", "/.well-known/caldav"), ("PROPFIND", "/dav/")]


def test_non_multistatus_answer_is_an_error():
    transport = httpx.MockTransport(lambda request: httpx.Response(403, text="forbidden"))
    with DavClient("https://caldav.example", "u", "p", transport=transport) as client:
        with pytest.raises(DavError) as caught:
            client.propfind("/", ["d:displayname"])
    assert caught.value.status == 403


def test_multistatus_ignores_properties_the_server_did_not_return():
    xml = (
        '<d:multistatus xmlns:d="DAV:"><d:response><d:href>/cal/a%20b.ics</d:href>'
        "<d:propstat><d:prop><d:getetag>\"e1\"</d:getetag></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
        "<d:propstat><d:prop><d:displayname/></d:prop><d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>"
        "</d:response><d:sync-token>tok</d:sync-token></d:multistatus>"
    )
    [response], token = parse_multistatus(xml)
    assert response.path == "/cal/a b.ics"
    assert response.text("DAV:", "getetag") == '"e1"'
    assert response.text("DAV:", "displayname") is None
    assert token == "tok"
