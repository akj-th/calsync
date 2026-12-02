"""네이버·구글 서버와 주고받는 부분, 로그인, 상태 저장 테스트."""

import threading
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from fakes import PASSWORD, TOKEN, USER, FakeGoogle, FakeNaver, ics

from calsync import cli

from calsync.config import (
    ConfigError,
    GoogleConfig,
    calendar_map,
    google_config,
    remove_env_value,
    save_calendar_map,
    save_env_value,
    sync_settings,
)
from calsync.dav import DavClient
from calsync.google_api import (
    SCOPE,
    AlreadyExists,
    GoogleCalendar,
    GoogleError,
    GoogleStale,
    SyncTokenExpired,
)
from calsync.google_auth import (
    GoogleAuthError,
    authorization_url,
    login,
    refresh_access_token,
)
from calsync.naver import Naver, NaverError, Stale
from calsync.planner import Pair
from calsync.state import (
    EncryptedFileStateStore,
    FileStateStore,
    State,
    StateError,
    open_state_store,
)

# ---------------------------------------------------------------- 네이버


@pytest.fixture
def naver_world():
    server = FakeNaver()
    family = server.add_calendar("fam", "우리 가족", shared=True)
    with DavClient("https://caldav.example", USER, PASSWORD, transport=server.transport()) as dav:
        yield server, family, Naver(dav, USER)


def test_naver_lists_and_downloads_events(naver_world):
    server, family, naver = naver_world
    server.store(family, ics("a@naver.com", "가"))
    server.store(family, ics("b@naver.com", "나 & <다>"))

    etags = naver.list_etags(family)
    assert sorted(etags) == [f"{family}a%40naver.com.ics", f"{family}b%40naver.com.ics"]
    texts = naver.fetch(family, list(etags))
    assert set(texts) == set(etags)
    assert "SUMMARY:나 & <다>" in texts[f"{family}b%40naver.com.ics"]


def test_naver_paths_are_written_one_way_however_the_server_spells_them():
    from calsync.ids import collection_of, resource_key

    listed = "/caldav/me/calendar/fam/2024-abc%3Adef%40naver.com.ics"  # 목록 조회의 표기
    single = "/caldav/me/calendar/fam/2024-abc:def@naver.com.ics"  # 단건 조회의 표기
    assert resource_key(listed) == resource_key(single) == listed
    assert collection_of(listed) == collection_of(single) == "/caldav/me/calendar/fam"
    slash = "/caldav/me/calendar/fam/a%2Fb.ics"  # UID 안의 / 는 경로 구분자로 바뀌면 안 됨
    assert resource_key(slash) == slash and collection_of(slash) == "/caldav/me/calendar/fam"


def test_naver_request_is_sent_again_after_a_passing_error(naver_world):
    # 네이버는 멀쩡한 요청에 가끔 401 이나 5xx 를 한 번씩 돌려줍니다.
    server, family, naver = naver_world
    server.store(family, ics("a@naver.com"))
    hiccups = iter([401, 503])

    def flaky(request: httpx.Request):
        status = next(hiccups, None)
        return httpx.Response(status) if status else None

    server.fail = flaky
    assert len(naver.list_etags(family)) == 1
    assert len(server.log) == 3  # 두 번 실패하고 세 번째에 성공


def test_naver_gives_up_after_repeated_errors(naver_world):
    server, family, naver = naver_world
    server.fail = lambda request: httpx.Response(503)
    with pytest.raises(NaverError):
        naver.list_etags(family)
    assert len(server.log) == 3  # 처음 한 번 + 다시 두 번


def test_naver_download_falls_back_to_one_by_one(naver_world):
    server, family, naver = naver_world
    server.store(family, ics("a@naver.com"))
    server.fail = lambda request: httpx.Response(500) if request.method == "REPORT" else None
    etags = naver.list_etags(family)
    assert set(naver.fetch(family, list(etags))) == set(etags)


def test_naver_create_reports_where_the_event_was_stored(naver_world):
    server, family, naver = naver_world
    href, etag = naver.create(family, "g1@google.com", ics("g1@google.com"))
    assert href == f"{family}g1%40google.com.ics"
    assert naver.stat(href) == (href, etag)
    with pytest.raises(Stale):  # 같은 UID 를 다시 만들려 하면 덮어쓰지 않고 멈춤
        naver.create(family, "g1@google.com", ics("g1@google.com", "다른 내용"))
    assert "SUMMARY:일정" in server.text(f"{family}g1@google.com.ics")


def test_naver_update_refuses_to_overwrite_a_newer_version(naver_world):
    server, family, naver = naver_world
    href, etag = naver.create(family, "a@naver.com", ics("a@naver.com", "처음"))
    newer = naver.update(href, ics("a@naver.com", "둘째"), etag)
    assert newer != etag
    with pytest.raises(Stale):
        naver.update(href, ics("a@naver.com", "옛 버전을 본 채로 수정"), etag)
    assert "SUMMARY:둘째" in server.text(f"{family}a@naver.com.ics")


def test_naver_delete_checks_the_version_itself(naver_world):
    # 네이버는 삭제 요청의 If-Match 를 무시하므로, 지우기 전에 직접 버전을 확인합니다.
    server, family, naver = naver_world
    href, etag = naver.create(family, "a@naver.com", ics("a@naver.com"))
    newer = naver.update(href, ics("a@naver.com", "그 사이 수정"), etag)
    with pytest.raises(Stale):
        naver.delete(href, etag)
    assert server.items  # 지워지지 않음
    naver.delete(href, newer)
    assert server.items == {}
    naver.delete(href, newer)  # 이미 없으면 조용히 통과


def test_naver_delete_is_verified_not_trusted(naver_world):
    server, family, naver = naver_world
    href, etag = naver.create(family, "a@naver.com", ics("a@naver.com"))
    server.fail = lambda request: httpx.Response(204) if request.method == "DELETE" else None
    with pytest.raises(NaverError, match="그대로 남아"):
        naver.delete(href, etag)


# ---------------------------------------------------------------- 구글


@pytest.fixture
def google_world():
    server = FakeGoogle()
    with GoogleCalendar(
        TOKEN, server.calendar_id, transport=server.transport(), sleep=lambda seconds: None
    ) as google:
        yield server, google


def test_google_list_follows_pages_and_sync_tokens(google_world):
    server, google = google_world
    for index in range(5):
        server.user_create(summary=f"일정 {index}")
    server.page_limit = 2

    items, token = google.list_events()
    assert len(items) == 5 and token

    assert google.list_events(token) == ([], token)
    server.user_edit(items[0]["id"], summary="수정")
    server.user_delete(items[1]["id"])
    changed, _ = google.list_events(token)
    assert {(e["id"], e["status"]) for e in changed} == {
        (items[0]["id"], "confirmed"),
        (items[1]["id"], "cancelled"),
    }
    assert len(google.list_events()[0]) == 4  # 전체 목록에는 지워진 일정이 없음


def test_google_expired_sync_token(google_world):
    server, google = google_world
    server.expired.add("st-old")
    with pytest.raises(SyncTokenExpired):
        google.list_events("st-old")


def test_google_write_errors_are_distinguished(google_world):
    server, google = google_world
    created = google.insert_event({"id": "abcde12345", "summary": "하나"})
    with pytest.raises(AlreadyExists):
        google.insert_event({"id": "abcde12345", "summary": "둘"})
    with pytest.raises(GoogleStale):
        google.patch_event("abcde12345", {"summary": "옛 버전 기준"}, etag='"0"')
    patched = google.patch_event("abcde12345", {"summary": "수정"}, etag=created["etag"])
    with pytest.raises(GoogleStale):
        google.delete_event("abcde12345", etag=created["etag"])
    google.delete_event("abcde12345", etag=patched["etag"])
    google.delete_event("abcde12345")  # 이미 지워졌으면 조용히 통과
    google.delete_event("nothere00")
    assert google.get_event("nothere00") is None


def test_google_temporary_errors_are_retried(google_world):
    server, google = google_world
    failures = iter([503, 429])

    def flaky(request: httpx.Request):
        status = next(failures, None)
        return httpx.Response(status, json={"error": {"message": "잠시 후 다시"}}) if status else None

    server.fail = flaky
    assert google.insert_event({"summary": "재시도 끝에 성공"})["summary"] == "재시도 끝에 성공"
    assert len(server.log) == 3


def test_google_errors_explain_what_to_do():
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            403, json={"error": {"message": "x", "errors": [{"reason": "accessNotConfigured"}]}}
        )
    )
    with GoogleCalendar(TOKEN, "cal", transport=transport) as google:
        with pytest.raises(GoogleError, match="Google Calendar API"):
            google.list_events()


def test_google_calendar_can_be_created_and_found(google_world):
    server, google = google_world
    created = google.create_calendar("가족", "Asia/Seoul")
    assert google.get_calendar(created["id"])["summary"] == "가족"
    assert google.get_calendar("없는캘린더") is None


# ---------------------------------------------------------------- 구글 로그인


CONFIG = GoogleConfig("client-id", "client-secret", "refresh-1")


def token_server(payload: dict, status: int = 200):
    seen: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        return httpx.Response(status, json=payload)

    return httpx.MockTransport(handle), seen


def test_access_token_is_renewed_with_the_refresh_token():
    transport, seen = token_server({"access_token": "fresh", "expires_in": 3599})
    assert refresh_access_token(CONFIG, transport=transport) == "fresh"
    assert seen == [
        {
            "client_id": "client-id",
            "client_secret": "client-secret",
            "refresh_token": "refresh-1",
            "grant_type": "refresh_token",
        }
    ]


def test_expired_refresh_token_tells_the_user_to_log_in_again():
    transport, _ = token_server({"error": "invalid_grant"}, status=400)
    with pytest.raises(GoogleAuthError, match="calsync auth"):
        refresh_access_token(CONFIG, transport=transport)
    transport, _ = token_server({"error": "invalid_client"}, status=401)
    with pytest.raises(GoogleAuthError, match="GOOGLE_CLIENT_SECRET"):
        refresh_access_token(CONFIG, transport=transport)


def test_authorization_url_asks_only_for_the_app_created_calendar_scope():
    query = parse_qs(urlsplit(authorization_url("cid", "http://127.0.0.1:1234", "st", "ch")).query)
    assert query["scope"] == [SCOPE] and SCOPE.endswith("/calendar.app.created")
    assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
    assert query["code_challenge_method"] == ["S256"] and query["redirect_uri"] == ["http://127.0.0.1:1234"]


def browser_that_approves(code: str = "one-time-code"):
    """로그인 창 대신, 승인하고 돌아오는 브라우저를 흉내 냅니다."""

    def open_browser(url: str) -> None:
        query = parse_qs(urlsplit(url).query)
        back = f"{query['redirect_uri'][0]}/?code={code}&state={query['state'][0]}"
        threading.Thread(target=lambda: httpx.get(back, timeout=10), daemon=True).start()

    return open_browser


def test_login_returns_a_refresh_token():
    transport, seen = token_server({"access_token": "a", "refresh_token": "r-new", "scope": SCOPE})
    tokens = login(
        CONFIG, say=lambda line: None, open_browser=browser_that_approves(), timeout=10, transport=transport
    )
    assert tokens["refresh_token"] == "r-new"
    assert seen[0]["code"] == "one-time-code" and seen[0]["grant_type"] == "authorization_code"
    assert len(seen[0]["code_verifier"]) >= 43


def test_login_without_calendar_permission_is_rejected():
    transport, _ = token_server({"access_token": "a", "refresh_token": "r", "scope": "openid"})
    with pytest.raises(GoogleAuthError, match="캘린더 권한"):
        login(
            CONFIG, say=lambda line: None, open_browser=browser_that_approves(), timeout=10, transport=transport
        )


def test_login_times_out_when_nobody_logs_in():
    with pytest.raises(GoogleAuthError, match="시간이 초과"):
        login(CONFIG, say=lambda line: None, open_browser=lambda url: None, timeout=0.3)


# ---------------------------------------------------------------- 상태 저장·설정


def test_state_is_kept_per_google_calendar(tmp_path):
    store = FileStateStore(tmp_path / "deep" / "state.json")
    assert store.load_all() == {}
    assert store.section("cal-a").load() == State(google_calendar_id="cal-a")  # 없으면 빈 기록

    state = State(google_calendar_id="cal-a", google_sync_token="st-3", google_dirty=False)
    state.pairs["u1"] = Pair("u1", "/cal/u1.ics", '"e1"', "gid1", '"7"', "hash")
    state.note_conflict({"uid": "u1", "kept": "naver"})
    store.section("cal-a").save(state)
    other = State(google_calendar_id="cal-b", google_sync_token="st-9")
    store.section("cal-b").save(other)

    assert store.section("cal-a").load() == state  # 다른 캘린더를 저장해도 그대로
    assert store.load_all() == {"cal-a": state, "cal-b": other}
    assert not list(tmp_path.glob("**/*.tmp"))


def test_state_file_of_the_old_single_calendar_layout_is_still_read(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(
        '{"version": 1, "google_calendar_id": "cal-a", "google_sync_token": "st-1", '
        '"google_dirty": false, "conflicts": [], "pairs": [{"uid": "u1", '
        '"naver_href": "/cal/u1.ics", "naver_etag": "e", "google_id": "g", '
        '"google_etag": "t", "synced_hash": "h"}]}',
        encoding="utf-8",
    )
    loaded = FileStateStore(path).section("cal-a").load()
    assert loaded.google_sync_token == "st-1" and set(loaded.pairs) == {"u1"}


def test_encrypted_state_is_unreadable_without_the_key(tmp_path):
    key, other_key = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    store = EncryptedFileStateStore(tmp_path / "state.enc", key)
    state = State(google_calendar_id="cal-a")
    state.pairs["u1"] = Pair("u1", "/cal/비밀 일정.ics", '"e1"', "gid1", '"7"', "hash")
    store.section("cal-a").save(state)

    raw = (tmp_path / "state.enc").read_bytes()
    assert b"gid1" not in raw and "비밀 일정".encode() not in raw
    assert EncryptedFileStateStore(tmp_path / "state.enc", key).load_all() == {"cal-a": state}

    # 내용이 그대로면 파일을 다시 쓰지 않습니다(자동 실행에서 불필요한 저장을 막음).
    store.section("cal-a").save(state)
    assert (tmp_path / "state.enc").read_bytes() == raw

    # 다른 열쇠로는 열 수 없고, 기록이 없는 것으로 보고 새로 시작합니다.
    stranger = EncryptedFileStateStore(tmp_path / "state.enc", other_key)
    assert stranger.load_all() == {} and stranger.unreadable
    with pytest.raises(StateError, match="STATE_KEY"):
        EncryptedFileStateStore(tmp_path / "state.enc", "열쇠가 아님")


def test_plain_state_moves_into_the_encrypted_file_once_a_key_exists(tmp_path):
    plain = open_state_store("", tmp_path)
    state = State(google_calendar_id="cal-a", google_sync_token="st-1")
    plain.section("cal-a").save(state)
    assert (tmp_path / "state.json").exists()

    locked = open_state_store(Fernet.generate_key().decode(), tmp_path)
    assert locked.load_all() == {"cal-a": state}
    assert (tmp_path / "state.enc").exists() and not (tmp_path / "state.json").exists()


def test_broken_state_file_is_reported(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{ 깨진 파일", encoding="utf-8")
    with pytest.raises(StateError):
        FileStateStore(path).load_all()


def test_only_recent_conflict_notes_are_kept():
    state = State()
    for index in range(60):
        state.note_conflict({"n": index})
    assert len(state.conflicts) == 50 and state.conflicts[-1] == {"n": 59}


def test_settings_come_from_the_environment(monkeypatch, tmp_path):
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN", "CALENDAR_MAP"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError, match="GOOGLE_CLIENT_ID"):
        google_config()
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    assert google_config(for_login=True).client_id == "cid"
    with pytest.raises(ConfigError, match="calsync auth"):
        google_config()

    monkeypatch.setenv("NAVER_CALENDARS", " 우리 가족 , 내 캘린더 ")
    monkeypatch.setenv("SYNC_DIRECTION", "both")
    settings = sync_settings()
    assert settings.calendars == ("우리 가족", "내 캘린더") and settings.direction == "both"
    monkeypatch.setenv("SYNC_DIRECTION", "sideways")
    with pytest.raises(ConfigError, match="SYNC_DIRECTION"):
        sync_settings()

    env = tmp_path / ".env"
    env.write_text("# 주석\nNAVER_ID=someone\nGOOGLE_REFRESH_TOKEN=\nOLD_KEY=x\n", encoding="utf-8")
    save_env_value("GOOGLE_REFRESH_TOKEN", "1//token-value", env)
    text = env.read_text(encoding="utf-8")
    assert "GOOGLE_REFRESH_TOKEN=1//token-value" in text and "NAVER_ID=someone" in text and "# 주석" in text

    # 네이버 캘린더 ↔ 구글 캘린더 연결은 한 줄로 저장하고 다시 읽습니다.
    assert calendar_map() == {}
    mapping = {"3605012": "abc@group.calendar.google.com", "6975957a-a87b": "def@group.calendar.google.com"}
    save_calendar_map(mapping, env)
    assert calendar_map() == mapping
    assert "CALENDAR_MAP=3605012=abc@group.calendar.google.com,6975957a-a87b=def@" in env.read_text(encoding="utf-8")

    remove_env_value("OLD_KEY", env)
    assert "OLD_KEY" not in env.read_text(encoding="utf-8")


# ---------------------------------------------------------------- 명령


ENV_NAMES = (
    "NAVER_ID",
    "NAVER_APP_PASSWORD",
    "NAVER_CALDAV_URL",
    "NAVER_CALENDARS",
    "SYNC_DIRECTION",
    "SYNC_CONFLICT",
    "SYNC_MAX_DELETES",
    "SYNC_TIMEZONE",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_REFRESH_TOKEN",
    "CALENDAR_MAP",
    "STATE_KEY",
    "GITHUB_ACTIONS",
)


@pytest.fixture
def empty_folder(monkeypatch, tmp_path):
    """설정이 하나도 없는 빈 폴더에서 명령을 실행하는 상황."""
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_missing_settings_end_with_the_needs_setup_code(empty_folder, capsys):
    # 자동 실행은 이 코드(3)를 받으면 10분마다 실패를 반복하지 않고 스스로 멈춥니다.
    assert cli.main(["sync"]) == cli.EXIT_NEEDS_SETUP
    assert "NAVER_ID" in capsys.readouterr().err


def test_secret_command_bundles_the_settings_for_github(empty_folder, monkeypatch, capsys):
    filled = {
        "NAVER_ID": "someone",
        "NAVER_APP_PASSWORD": "APP-PASSWORD",
        "GOOGLE_CLIENT_ID": "cid",
        "GOOGLE_CLIENT_SECRET": "csecret",
        "GOOGLE_REFRESH_TOKEN": "1//refresh",
        "CALENDAR_MAP": "111=a@group.calendar.google.com",
        "SYNC_DIRECTION": "both",
    }
    for name, value in filled.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("NAVER_CALENDARS", "")  # 비어 있는 항목은 넣지 않음

    assert cli.main(["secret", "--to-file"]) == 0

    bundle = (empty_folder / ".calsync" / "github-secret.txt").read_text(encoding="utf-8")
    lines = dict(line.split("=", 1) for line in bundle.splitlines())
    assert {k: lines[k] for k in filled} == filled and "NAVER_CALENDARS" not in lines
    Fernet(lines["STATE_KEY"].encode())  # 기록을 잠글 열쇠가 새로 만들어져 함께 들어감
    assert f"STATE_KEY={lines['STATE_KEY']}" in (empty_folder / ".env").read_text(encoding="utf-8")
    shown = capsys.readouterr().out
    assert "CALSYNC_ENV" in shown and "APP-PASSWORD" not in shown and "1//refresh" not in shown
