"""네이버 캘린더(CalDAV)에서 캘린더 찾기·일정 읽기·쓰기.

실제 네이버 계정으로 확인한 동작에 맞춰 작성했습니다(2026-12 기준).
- 일정은 어떤 경로로 올리든 항상 `<캘린더>/<UID>.ics` 에 저장됩니다.
- ETag 는 `"2026-12-01 12:34:53"` 처럼 초 단위 수정 시각이고, PROPFIND 로만 받을 수
  있습니다(GET·PUT 응답에는 없음). 그래서 쓴 뒤에 한 번 더 물어봅니다.
- 수정(PUT)의 `If-Match` 는 지켜집니다: 그 사이 다른 사람이 고쳤으면 412 로 거절됩니다.
- 생성의 `If-None-Match: *` 와 삭제(DELETE)의 `If-Match` 는 무시됩니다. 없는 일정을
  지워도 204 가 옵니다. 그래서 삭제 전후로 직접 확인합니다.
- 캘린더 자체를 새로 만드는 요청(MKCALENDAR)은 거절됩니다(406). 캘린더는 네이버 캘린더
  화면에서 사람이 만들어야 합니다.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .dav import CALDAV, CALSERVER, DAV, DavClient, DavError, DavResponse, multiget_body, tag
from .ids import collection_of, decoded_path, naver_resource_name, resource_key

__all__ = [
    "CalendarInfo",
    "LoginFailed",
    "Naver",
    "NaverError",
    "Stale",
    "collection_of",
    "decoded_path",
    "discover",
    "find_calendar",
    "list_calendars",
    "resource_key",
]

_CHUNK = 50  # 한 번에 내려받는 일정 수
_OK = (200, 201, 204)

_CALENDAR_PROPS = [
    "d:displayname",
    "d:resourcetype",
    "d:owner",
    "d:sync-token",
    "cs:getctag",
    "d:supported-report-set",
    "d:current-user-privilege-set",
    "c:supported-calendar-component-set",
]


class NaverError(Exception):
    """네이버 쪽 작업을 진행할 수 없을 때. 메시지를 사용자에게 그대로 보여 줍니다."""


class LoginFailed(NaverError):
    """아이디나 애플리케이션 비밀번호가 거절됨. 사람이 고쳐야 해결됩니다."""


class Stale(NaverError):
    """우리가 본 뒤로 일정이 또 바뀌어, 덮어쓰지 않고 물러날 때."""


@dataclass
class CalendarInfo:
    name: str
    href: str
    components: list[str] = field(default_factory=list)
    can_write: bool | None = None  # None = 서버가 알려 주지 않음
    shared: bool | None = None  # 다른 사람 소유의 캘린더인지
    has_ctag: bool = False
    has_sync_token: bool = False
    reports: list[str] = field(default_factory=list)

    @property
    def holds_events(self) -> bool:
        return not self.components or "VEVENT" in self.components


def _href_in(response: DavResponse, namespace: str, name: str) -> str | None:
    element = response.props.get(tag(namespace, name))
    if element is None:
        return None
    href = element.findtext(tag(DAV, "href"))
    return href.strip() if href else None


# ---------------------------------------------------------------- 캘린더 찾기


def discover(client: DavClient, user: str, attempts: list[dict] | None = None) -> tuple[str | None, str | None]:
    """내 계정 경로(principal)와 캘린더 모음 경로(home)를 찾습니다."""
    attempts = attempts if attempts is not None else []
    principal = home = None
    props = ["d:current-user-principal", "c:calendar-home-set"]
    candidates = ["/", "/.well-known/caldav", f"/principals/users/{user}/", f"/caldav/{user}/"]
    for path in candidates:
        try:
            responses = client.propfind(path, props, depth=0)
            attempts.append({"request": f"PROPFIND {path}", "status": 207})
        except DavError as exc:
            attempts.append({"request": f"PROPFIND {path}", "status": exc.status})
            if exc.status == 401:
                raise LoginFailed(
                    "네이버 로그인에 실패했습니다(HTTP 401).\n"
                    "- NAVER_ID 는 @naver.com 을 뺀 아이디만 적습니다.\n"
                    "- NAVER_APP_PASSWORD 는 네이버 로그인 비밀번호가 아니라, 2단계 인증을 켠 뒤\n"
                    "  발급받는 '애플리케이션 비밀번호'입니다.\n"
                    "- 내 컴퓨터에서는 되는데 자동 실행에서만 실패한다면, 네이버 보안설정의\n"
                    "  '해외 로그인 차단'이 켜져 있는지 확인하세요(자동 실행 서버는 해외에 있습니다)."
                ) from exc
            continue
        for response in responses:
            principal = principal or _href_in(response, DAV, "current-user-principal")
            home = home or _href_in(response, CALDAV, "calendar-home-set")
        if principal or home:
            break

    if principal and not home:
        try:
            for response in client.propfind(principal, ["c:calendar-home-set"], depth=0):
                home = home or _href_in(response, CALDAV, "calendar-home-set")
            attempts.append({"request": f"PROPFIND {principal}", "status": 207})
        except DavError as exc:
            attempts.append({"request": f"PROPFIND {principal}", "status": exc.status})

    if not home:  # 알려진 네이버 경로로 한 번 더 시도
        guess = f"/caldav/{user}/calendar/"
        try:
            if list_calendars(client, guess, principal):
                home = guess
            attempts.append({"request": f"PROPFIND {guess}", "status": 207})
        except DavError as exc:
            attempts.append({"request": f"PROPFIND {guess}", "status": exc.status})
    return principal, home


def _calendar_from(response: DavResponse, principal: str | None) -> CalendarInfo | None:
    if "calendar" not in response.child_names(DAV, "resourcetype"):
        return None
    component_set = response.props.get(tag(CALDAV, "supported-calendar-component-set"))
    components = (
        [c.get("name", "") for c in component_set.iter(tag(CALDAV, "comp"))]
        if component_set is not None
        else []
    )
    privileges = response.child_names(DAV, "current-user-privilege-set")
    can_write = None
    if privileges:
        can_write = any(p in privileges for p in ("write", "write-content", "all", "bind"))
    owner = _href_in(response, DAV, "owner")
    shared = None
    if owner and principal:
        shared = decoded_path(owner) != decoded_path(principal)
    return CalendarInfo(
        name=response.text(DAV, "displayname") or "(이름 없음)",
        href=response.href,
        components=[c for c in components if c],
        can_write=can_write,
        shared=shared,
        has_ctag=response.text(CALSERVER, "getctag") is not None,
        has_sync_token=response.text(DAV, "sync-token") is not None,
        reports=[
            name
            for name in response.child_names(DAV, "supported-report-set")
            if name not in ("supported-report", "report")
        ],
    )


def list_calendars(client: DavClient, home: str, principal: str | None) -> list[CalendarInfo]:
    try:
        responses = client.propfind(home, _CALENDAR_PROPS, depth=1)
    except DavError:
        # 일부 서버는 모르는 속성을 물으면 거절하므로 최소 속성으로 다시 시도
        responses = client.propfind(home, ["d:displayname", "d:resourcetype"], depth=1)
    calendars = [_calendar_from(r, principal) for r in responses]
    return [c for c in calendars if c is not None]


def find_calendar(
    calendars: list[CalendarInfo], wanted: str, *, by_number: bool = True
) -> CalendarInfo | None:
    """이름(대소문자 무시) 또는 1부터 시작하는 번호로 캘린더를 고릅니다."""
    wanted = wanted.strip()
    if by_number and wanted.isdigit() and 1 <= int(wanted) <= len(calendars):
        return calendars[int(wanted) - 1]
    matches = [c for c in calendars if c.name.strip().lower() == wanted.lower()]
    return matches[0] if len(matches) == 1 else None


# ---------------------------------------------------------------- 일정 읽기·쓰기


class Naver:
    """동기화에 필요한 네이버 작업 모음."""

    def __init__(self, client: DavClient, user: str) -> None:
        self.client = client
        self.user = user

    def calendars(self) -> list[CalendarInfo]:
        principal, home = discover(self.client, self.user)
        if not home:
            raise NaverError("네이버에 로그인은 됐지만 캘린더 위치를 찾지 못했습니다.")
        return list_calendars(self.client, home, principal)

    def list_etags(self, calendar_href: str) -> dict[str, str]:
        """캘린더 안 모든 일정의 {경로: ETag}. 변경 여부는 이 목록으로 판단합니다."""
        try:
            responses = self.client.propfind(calendar_href, ["d:getetag"], depth=1)
        except DavError as exc:
            raise NaverError(f"네이버 캘린더 목록을 읽지 못했습니다(HTTP {exc.status}).") from exc
        own = decoded_path(calendar_href)
        result: dict[str, str] = {}
        for response in responses:
            etag = response.text(DAV, "getetag")
            if etag and decoded_path(response.href) != own:
                result[resource_key(response.href)] = etag
        return result

    def fetch(self, calendar_href: str, hrefs: list[str]) -> dict[str, str]:
        """일정 원문(ICS)을 {경로: 본문} 으로 내려받습니다. 못 받은 항목은 빠집니다."""
        wanted = {decoded_path(h): h for h in hrefs}
        texts: dict[str, str] = {}
        try:
            for start in range(0, len(hrefs), _CHUNK):
                body = multiget_body(hrefs[start : start + _CHUNK])
                responses, _ = self.client.report(calendar_href, body)
                for response in responses:
                    data = response.text(CALDAV, "calendar-data")
                    key = wanted.get(decoded_path(response.href))
                    if data and key:
                        texts[key] = data
        except DavError:
            pass  # 한꺼번에 받기가 안 되면 아래에서 한 건씩 받습니다
        for href in hrefs:
            if href not in texts:
                text = self.get(href)
                if text is not None:
                    texts[href] = text
        return texts

    def get(self, href: str) -> str | None:
        response = self.client.get(href)
        return response.text if response.status_code == 200 else None

    def stat(self, href: str) -> tuple[str, str] | None:
        """일정이 있으면 (서버가 쓰는 경로, 현재 ETag), 없으면 None."""
        try:
            responses = self.client.propfind(href, ["d:getetag"], depth=0)
        except DavError as exc:
            if exc.status in (404, 410):
                return None
            raise NaverError(f"네이버 일정 상태를 확인하지 못했습니다(HTTP {exc.status}).") from exc
        for response in responses:
            etag = response.text(DAV, "getetag")
            if etag:
                return resource_key(response.href), etag
        return None

    def create(self, calendar_href: str, uid: str, ics: str) -> tuple[str, str]:
        """새 일정을 올리고 (저장된 경로, ETag) 를 돌려줍니다."""
        path = calendar_href.rstrip("/") + "/" + naver_resource_name(uid)
        if self.stat(path) is not None:
            # 네이버는 같은 UID 를 올리면 말없이 덮어쓰므로, 올리기 전에 직접 확인합니다.
            raise Stale("같은 UID 의 일정이 네이버에 이미 있어 덮어쓰지 않았습니다.")
        response = self.client.put(path, ics)
        if response.status_code not in _OK:
            raise NaverError(f"네이버에 일정을 만들지 못했습니다(HTTP {response.status_code}).")
        found = self.stat(path)
        if found is None:
            raise NaverError("네이버에 일정을 올렸지만 저장된 위치를 확인하지 못했습니다.")
        return found

    def update(self, href: str, ics: str, etag: str) -> str:
        """기존 일정을 덮어쓰고 새 ETag 를 돌려줍니다. 그 사이 바뀌었으면 Stale."""
        response = self.client.put(href, ics, if_match=etag)
        if response.status_code == 412:
            raise Stale("그 사이 네이버에서 일정이 또 바뀌어 덮어쓰지 않았습니다.")
        if response.status_code not in _OK:
            raise NaverError(f"네이버 일정을 수정하지 못했습니다(HTTP {response.status_code}).")
        found = self.stat(href)
        if found is None:
            raise NaverError("네이버 일정을 수정했지만 결과를 확인하지 못했습니다.")
        return found[1]

    def delete(self, href: str, etag: str | None) -> None:
        """일정을 지웁니다. `etag` 를 주면 그 사이 바뀐 일정은 지우지 않습니다(Stale)."""
        found = self.stat(href)
        if found is None:
            return  # 이미 없음
        if etag is not None and found[1] != etag:
            raise Stale("그 사이 네이버에서 일정이 바뀌어 지우지 않았습니다.")
        response = self.client.delete(href)
        if response.status_code not in (*_OK, 404, 410):
            raise NaverError(f"네이버 일정을 지우지 못했습니다(HTTP {response.status_code}).")
        if self.stat(href) is not None:
            raise NaverError("네이버에 삭제를 요청했지만 일정이 그대로 남아 있습니다.")
