"""구글 캘린더 API(v3) 요청. 필요한 몇 가지만 직접 호출합니다.

권한은 `calendar.app.created` 하나만 씁니다. 이 권한으로는 "이 앱이 만든 보조 캘린더"만
읽고 쓸 수 있어서, 회사 기본 캘린더나 구독 중인 다른 캘린더에는 아예 접근할 수 없습니다.
"""

from __future__ import annotations

import time
from typing import Callable
from urllib.parse import quote

import httpx

API_BASE = "https://www.googleapis.com/calendar/v3"
SCOPE = "https://www.googleapis.com/auth/calendar.app.created"

_RETRY_STATUS = {429, 500, 502, 503, 504}
_RETRY_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "backendError"}
_PAGE_SIZE = 2500


class GoogleError(Exception):
    """구글 쪽 작업을 진행할 수 없을 때. 메시지를 사용자에게 그대로 보여 줍니다."""

    def __init__(self, message: str, status: int | None = None, reason: str = "") -> None:
        super().__init__(message)
        self.status, self.reason = status, reason


class SyncTokenExpired(GoogleError):
    """'바뀐 것만' 조회용 토큰이 만료됨: 전체를 다시 읽어야 합니다."""


class AlreadyExists(GoogleError):
    """같은 ID 의 일정이 이미 있음(지워진 일정 포함)."""


class GoogleStale(GoogleError):
    """우리가 본 뒤로 일정이 또 바뀌어, 덮어쓰지 않고 물러날 때."""


def _reason(response: httpx.Response) -> tuple[str, str]:
    """구글 오류 응답에서 (사유 코드, 설명) 을 꺼냅니다."""
    try:
        error = response.json().get("error", {})
    except Exception:  # noqa: BLE001
        return "", ""
    if isinstance(error, str):  # 토큰 발급 쪽 오류 형식
        return error, str(response.json().get("error_description", ""))
    details = error.get("errors") or [{}]
    return str(details[0].get("reason", "")), str(error.get("message", ""))


class GoogleCalendar:
    def __init__(
        self,
        access_token: str,
        calendar_id: str = "",
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.calendar_id = calendar_id
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=API_BASE,
            timeout=timeout,
            headers={"Authorization": f"Bearer {access_token}", "User-Agent": "calsync/0.1"},
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "GoogleCalendar":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # 공통 ----------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
        etag: str | None = None,
    ) -> httpx.Response:
        """요청을 보냅니다. 일시적인 오류(과다 요청, 서버 오류)는 잠시 뒤 다시 시도합니다."""
        headers = {"If-Match": etag} if etag else None
        response = None
        for attempt in range(4):
            response = self._http.request(method, path, params=params, json=body, headers=headers)
            reason, _ = _reason(response) if response.status_code >= 400 else ("", "")
            retry = response.status_code in _RETRY_STATUS or (
                response.status_code == 403 and reason in _RETRY_REASONS
            )
            if not retry or attempt == 3:
                break
            self._sleep(2**attempt)
        return response

    @staticmethod
    def _fail(action: str, response: httpx.Response) -> GoogleError:
        reason, message = _reason(response)
        hint = ""
        if response.status_code == 401:
            hint = " 구글 로그인이 만료됐습니다. `uv run calsync auth` 를 다시 실행하세요."
        elif response.status_code == 403 and reason in ("insufficientPermissions", "forbidden"):
            hint = " 이 캘린더에 쓸 권한이 없습니다. `uv run calsync auth` 로 만든 캘린더인지 확인하세요."
        elif response.status_code == 403 and reason == "accessNotConfigured":
            hint = (
                " Google Cloud Console 에서 'Google Calendar API' 를 사용 설정해야 합니다"
                "(API 및 서비스 → 라이브러리 → Google Calendar API → 사용). "
                "켠 뒤 1~2분 기다렸다가 같은 명령을 다시 실행하세요."
            )
        detail = f" [{reason}: {message}]" if reason or message else ""
        return GoogleError(
            f"구글 캘린더 {action} 실패(HTTP {response.status_code}).{hint}{detail}",
            response.status_code,
            reason,
        )

    def _events(self, suffix: str = "") -> str:
        return f"/calendars/{quote(self.calendar_id, safe='')}/events{suffix}"

    # 캘린더 --------------------------------------------------------------

    def create_calendar(self, summary: str, time_zone: str, description: str = "") -> dict:
        body = {"summary": summary, "timeZone": time_zone, "description": description}
        response = self._request("POST", "/calendars", body=body)
        if response.status_code != 200:
            raise self._fail("만들기", response)
        return response.json()

    def get_calendar(self, calendar_id: str | None = None) -> dict | None:
        target = quote(calendar_id or self.calendar_id, safe="")
        response = self._request("GET", f"/calendars/{target}")
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise self._fail("확인", response)
        return response.json()

    # 일정 읽기 -----------------------------------------------------------

    def list_events(self, sync_token: str | None = None) -> tuple[list[dict], str | None]:
        """일정 목록과 다음에 쓸 토큰을 돌려줍니다.

        `sync_token` 없이 부르면 지금 있는 일정 전체(지워진 일정 제외, 반복 일정에서
        한 회차만 지운 기록은 포함), 주면 그 뒤로 바뀌거나 지워진 것만 옵니다.
        """
        params: dict[str, str | int] = {"maxResults": _PAGE_SIZE, "singleEvents": "false"}
        if sync_token:
            params["syncToken"] = sync_token
        items: list[dict] = []
        while True:
            response = self._request("GET", self._events(), params=params)
            if response.status_code == 410:
                raise SyncTokenExpired("구글의 변경분 조회 토큰이 만료됐습니다.", 410)
            if response.status_code != 200:
                raise self._fail("목록 읽기", response)
            data = response.json()
            items.extend(data.get("items", []))
            page = data.get("nextPageToken")
            if not page:
                return items, data.get("nextSyncToken")
            params["pageToken"] = page

    def get_event(self, event_id: str) -> dict | None:
        response = self._request("GET", self._events("/" + quote(event_id, safe="")))
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise self._fail("일정 읽기", response)
        return response.json()

    def instance_at(self, event_id: str, original_start: str) -> dict | None:
        """반복 일정에서 원래 시작 시각이 `original_start` 인 회차 하나."""
        response = self._request(
            "GET",
            self._events("/" + quote(event_id, safe="") + "/instances"),
            params={"originalStart": original_start, "showDeleted": "true", "maxResults": 5},
        )
        if response.status_code != 200:
            return None
        items = response.json().get("items", [])
        return items[0] if items else None

    # 일정 쓰기 -----------------------------------------------------------

    def insert_event(self, body: dict) -> dict:
        response = self._request("POST", self._events(), params={"sendUpdates": "none"}, body=body)
        if response.status_code == 409:
            raise AlreadyExists("같은 ID 의 일정이 이미 있습니다.", 409)
        if response.status_code != 200:
            raise self._fail("일정 만들기", response)
        return response.json()

    def patch_event(self, event_id: str, body: dict, etag: str | None = None) -> dict:
        response = self._request(
            "PATCH",
            self._events("/" + quote(event_id, safe="")),
            params={"sendUpdates": "none"},
            body=body,
            etag=etag,
        )
        if response.status_code == 412:
            raise GoogleStale("그 사이 구글에서 일정이 또 바뀌어 덮어쓰지 않았습니다.", 412)
        if response.status_code != 200:
            raise self._fail("일정 수정", response)
        return response.json()

    def delete_event(self, event_id: str, etag: str | None = None) -> None:
        response = self._request(
            "DELETE",
            self._events("/" + quote(event_id, safe="")),
            params={"sendUpdates": "none"},
            etag=etag,
        )
        if response.status_code == 412:
            raise GoogleStale("그 사이 구글에서 일정이 바뀌어 지우지 않았습니다.", 412)
        if response.status_code not in (200, 204, 404, 410):  # 404·410 = 이미 없음
            raise self._fail("일정 삭제", response)
