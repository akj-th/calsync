"""테스트용 가짜 서버. 실제 네이버·구글 대신 메모리 안에서 요청을 처리합니다.

FakeNaver 는 실제 네이버 계정에서 확인한 동작을 그대로 흉내 냅니다.
- 일정은 어떤 경로로 올리든 `<캘린더>/<UID>.ics` 에 저장
- GET·PUT 응답에 ETag 없음(PROPFIND 로만 확인 가능)
- PUT 의 If-Match 는 지킴, If-None-Match 와 DELETE 의 If-Match 는 무시
- 없는 일정을 DELETE 해도 204
"""

from __future__ import annotations

import base64
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

import httpx

USER, PASSWORD = "tester", "app-password"
NS = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:cs="http://calendarserver.org/ns/"'


def ics(
    uid: str,
    summary: str = "일정",
    when: str = "DTSTART;TZID=Asia/Seoul:20261201T100000\r\nDTEND;TZID=Asia/Seoul:20261201T110000",
    *,
    modified: str = "20261101T000000Z",
    extra: str = "",
) -> str:
    """네이버가 돌려주는 모양의 일정 원문 한 건."""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//NAVER//KO",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{modified}",
        f"LAST-MODIFIED:{modified}",
        f"SUMMARY:{summary}",
        when,
        "X-NAVER-CATEGORY-COLOR:1",
    ]
    if extra:
        lines.append(extra)
    lines += ["END:VEVENT", "END:VCALENDAR", ""]
    return "\r\n".join(lines)


class FakeNaver:
    def __init__(self) -> None:
        self.home = f"/caldav/{USER}/calendar/"
        self.calendars: dict[str, dict] = {}  # 캘린더 경로 → 정보
        self.items: dict[str, tuple[str, str]] = {}  # 일정 경로(디코딩) → (etag, 본문)
        self.tick = 0
        self.log: list[tuple[str, str]] = []  # (메서드, 경로)
        self.fail: Callable[[httpx.Request], httpx.Response | None] | None = None

    # 테스트가 쓰는 조작 ------------------------------------------------

    def add_calendar(
        self, slug: str, name: str, *, kind: str = "VEVENT", shared: bool = False, write: bool = True
    ) -> str:
        href = f"{self.home}{slug}/"
        owner = "/principals/users/someone-else/" if shared else f"/principals/users/{USER}/"
        self.calendars[href] = {"name": name, "kind": kind, "owner": owner, "write": write}
        return href

    def store(self, calendar: str, text: str) -> str:
        """네이버 앱에서 사람이 일정을 만들거나 고친 것처럼 저장합니다."""
        uid = re.search(r"^UID:(.+?)\r?$", text, re.M).group(1)
        path = f"{calendar}{uid}.ics"
        self.tick += 1
        self.items[path] = (f'"2026-12-01 00:00:{self.tick:02d}"', text)
        return path

    def remove(self, path: str) -> None:
        del self.items[path]

    def paths(self, calendar: str) -> list[str]:
        return [p for p in self.items if p.startswith(calendar)]

    def text(self, path: str) -> str:
        return self.items[path][1]

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def writes(self) -> list[tuple[str, str]]:
        return [entry for entry in self.log if entry[0] in ("PUT", "DELETE")]

    # 응답 만들기 -------------------------------------------------------

    @staticmethod
    def multistatus(*responses: str, token: str = "") -> httpx.Response:
        sync = f"<d:sync-token>{token}</d:sync-token>" if token else ""
        xml = f'<?xml version="1.0"?><d:multistatus {NS}>{"".join(responses)}{sync}</d:multistatus>'
        return httpx.Response(207, text=xml)

    @staticmethod
    def entry(path: str, props: str) -> str:
        return (
            f"<d:response><d:href>{quote(path, safe='/')}</d:href><d:propstat><d:prop>{props}</d:prop>"
            "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        )

    def calendar_entry(self, href: str) -> str:
        info = self.calendars[href]
        privileges = "<d:privilege><d:read/></d:privilege>"
        if info["write"]:
            privileges += "<d:privilege><d:write/></d:privilege>"
        return self.entry(
            href,
            f"<d:displayname>{info['name']}</d:displayname>"
            "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
            f"<d:owner><d:href>{info['owner']}</d:href></d:owner>"
            "<cs:getctag>ctag-1</cs:getctag>"
            "<d:supported-report-set><d:supported-report><d:report><c:calendar-multiget/></d:report></d:supported-report>"
            "<d:supported-report><d:report><d:sync-collection/></d:report></d:supported-report></d:supported-report-set>"
            f"<d:current-user-privilege-set>{privileges}</d:current-user-privilege-set>"
            f'<c:supported-calendar-component-set><c:comp name="{info["kind"]}"/></c:supported-calendar-component-set>',
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        expected = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
        if request.headers.get("authorization") != expected:
            return httpx.Response(401)
        path = unquote(request.url.raw_path.decode("ascii").split("?")[0])
        method = request.method
        body = request.content.decode("utf-8")
        self.log.append((method, path))
        if self.fail is not None:
            forced = self.fail(request)
            if forced is not None:
                return forced

        if method == "PROPFIND":
            if path == "/":
                return self.multistatus(
                    self.entry("/", f"<d:current-user-principal><d:href>/principals/users/{USER}/</d:href></d:current-user-principal>")
                )
            if path == f"/principals/users/{USER}/":
                return self.multistatus(
                    self.entry(path, f"<c:calendar-home-set><d:href>{self.home}</d:href></c:calendar-home-set>")
                )
            if path == self.home:
                return self.multistatus(
                    self.entry(self.home, "<d:resourcetype><d:collection/></d:resourcetype>"),
                    *(self.calendar_entry(href) for href in self.calendars),
                )
            if path in self.calendars:
                return self.multistatus(
                    self.entry(path, "<d:resourcetype><d:collection/></d:resourcetype>"),
                    *(
                        self.entry(p, f"<d:getetag>{etag}</d:getetag>")
                        for p, (etag, _) in self.items.items()
                        if p.startswith(path)
                    ),
                )
            if path in self.items:
                # 실제 네이버처럼, 단건 조회에서는 경로를 인코딩하지 않은 채로 돌려줍니다.
                return self.multistatus(
                    "<d:response>"
                    f"<d:href>{path}</d:href><d:propstat><d:prop>"
                    f"<d:getetag>{self.items[path][0]}</d:getetag></d:prop>"
                    "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
                )
            return httpx.Response(404)

        if method == "REPORT" and path in self.calendars:
            mine = {p: v for p, v in self.items.items() if p.startswith(path)}
            if "sync-collection" in body:
                return self.multistatus(
                    *(self.entry(p, f"<d:getetag>{etag}</d:getetag>") for p, (etag, _) in mine.items()),
                    token="token-1",
                )
            wanted = [unquote(h) for h in re.findall(r"<d:href>([^<]+)</d:href>", body)]
            return self.multistatus(
                *(
                    self.entry(
                        p,
                        f"<d:getetag>{mine[p][0]}</d:getetag>"
                        f"<c:calendar-data>{mine[p][1].replace('&', '&amp;').replace('<', '&lt;')}</c:calendar-data>",
                    )
                    for p in wanted
                    if p in mine
                )
            )

        if method == "GET":
            if path not in self.items:
                return httpx.Response(404)
            return httpx.Response(200, text=self.items[path][1])  # 실제처럼 ETag 헤더 없음

        calendar = path.rsplit("/", 1)[0] + "/"
        if calendar not in self.calendars:
            return httpx.Response(404)
        if not self.calendars[calendar]["write"]:
            return httpx.Response(403)
        if method == "PUT":
            found = re.search(r"^UID:(.+?)\r?$", body, re.M)
            if not found:
                return httpx.Response(400)
            target = f"{calendar}{found.group(1)}.ics"  # 요청 경로가 아니라 UID 로 저장
            current = self.items.get(target, (None, None))[0]
            if "if-match" in request.headers and request.headers["if-match"] != current:
                return httpx.Response(412)
            # 실제 네이버처럼, 따로 고친 회차(RECURRENCE-ID)마다 본체에 EXDATE 를 덧붙여 저장합니다.
            for params, value in re.findall(r"^RECURRENCE-ID([^:\r\n]*):([^\r\n]+)", body, re.M):
                line = f"EXDATE{params}:{value}"
                if line not in body:
                    body = body.replace("END:VEVENT", f"{line}\r\nEND:VEVENT", 1)
            self.tick += 1
            self.items[target] = (f'"2026-12-01 00:00:{self.tick:02d}"', body)
            return httpx.Response(200 if current else 201)
        if method == "DELETE":
            self.items.pop(path, None)  # If-Match 는 무시, 없어도 204
            return httpx.Response(204)
        return httpx.Response(405)


# ---------------------------------------------------------------- 구글


TOKEN = "token-1"
_EVENT_ID = re.compile(r"[a-v0-9]{5,1024}")


def _stamp_to_node(stamp: str, master: dict) -> dict:
    """회차 ID 뒤의 시각 표시를 originalStartTime 노드로 바꿉니다."""
    if "T" not in stamp:
        day = datetime.strptime(stamp, "%Y%m%d").date()
        return {"date": day.isoformat()}
    zone_name = master["start"].get("timeZone", "Asia/Seoul")
    moment = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return {"dateTime": moment.astimezone(ZoneInfo(zone_name)).isoformat(), "timeZone": zone_name}


def _node_to_stamp(node: dict) -> str:
    if node.get("date"):
        return date.fromisoformat(node["date"]).strftime("%Y%m%d")
    moment = datetime.fromisoformat(node["dateTime"])
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _shift(node: dict, delta: timedelta) -> dict:
    if node.get("date"):
        return {"date": (date.fromisoformat(node["date"]) + delta).isoformat()}
    moment = datetime.fromisoformat(node["dateTime"]) + delta
    return {"dateTime": moment.isoformat(), "timeZone": node.get("timeZone")}


def _duration(master: dict) -> timedelta:
    if master["start"].get("date"):
        return date.fromisoformat(master["end"]["date"]) - date.fromisoformat(master["start"]["date"])
    return datetime.fromisoformat(master["end"]["dateTime"]) - datetime.fromisoformat(
        master["start"]["dateTime"]
    )


class FakeGoogle:
    def __init__(self, calendar_id: str = "family@group.calendar.google.com") -> None:
        self.calendar_id = calendar_id  # 따로 지정하지 않을 때 쓰는 기본 캘린더
        self.calendars: dict[str, dict] = {calendar_id: {"id": calendar_id, "summary": "가족"}}
        self.books: dict[str, dict[str, dict]] = {calendar_id: {}}  # 캘린더 ID → 일정들
        self._current = calendar_id
        self.rev = 0
        self.clock = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        self.next_id = 0
        self.page_limit = 2500
        self.expired: set[str] = set()
        self.log: list[tuple[str, str]] = []
        self.fail: Callable[[httpx.Request], httpx.Response | None] | None = None

    # 테스트가 쓰는 조작 ------------------------------------------------

    @property
    def events(self) -> dict[str, dict]:
        """지금 다루는 캘린더의 일정들(요청 처리 중에는 그 요청이 가리키는 캘린더)."""
        return self.books[self._current]

    def add_calendar(self, calendar_id: str, summary: str = "") -> str:
        self.calendars[calendar_id] = {"id": calendar_id, "summary": summary}
        self.books[calendar_id] = {}
        return calendar_id

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _touch(self, event: dict) -> dict:
        self.rev += 1
        self.clock += timedelta(minutes=1)
        event["_rev"] = self.rev
        event["etag"] = f'"{self.rev}"'
        event["updated"] = self.clock.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return event

    def user_create(self, calendar: str | None = None, **fields) -> str:
        """구글 캘린더 화면에서 사람이 일정을 만든 것처럼 추가합니다."""
        self.next_id += 1
        event_id = fields.pop("id", None) or f"g{self.next_id:04d}abc"
        event = {
            "id": event_id,
            "status": "confirmed",
            "iCalUID": f"{event_id}@google.com",
            "summary": "구글 일정",
            "start": {"dateTime": "2026-12-05T09:00:00+09:00", "timeZone": "Asia/Seoul"},
            "end": {"dateTime": "2026-12-05T10:00:00+09:00", "timeZone": "Asia/Seoul"},
            **fields,
        }
        self.books[calendar or self.calendar_id][event_id] = self._touch(event)
        return event_id

    def user_edit(self, event_id: str, calendar: str | None = None, **fields) -> None:
        event = self.books[calendar or self.calendar_id][event_id]
        event.update(fields)
        self._touch(event)

    def user_delete(self, event_id: str, calendar: str | None = None) -> None:
        event = self.books[calendar or self.calendar_id][event_id]
        event["status"] = "cancelled"
        self._touch(event)

    def live(self, calendar: str | None = None) -> dict[str, dict]:
        """지워지지 않은 일정(반복 일정의 개별 회차 제외)."""
        return {
            k: v
            for k, v in self.books[calendar or self.calendar_id].items()
            if v["status"] != "cancelled" and "recurringEventId" not in v
        }

    def writes(self) -> list[tuple[str, str]]:
        return [entry for entry in self.log if entry[0] in ("POST", "PATCH", "PUT", "DELETE")]

    # 요청 처리 ---------------------------------------------------------

    @staticmethod
    def _public(event: dict) -> dict:
        return {k: v for k, v in event.items() if not k.startswith("_")}

    @staticmethod
    def _error(status: int, reason: str) -> httpx.Response:
        return httpx.Response(
            status, json={"error": {"code": status, "message": reason, "errors": [{"reason": reason}]}}
        )

    def _materialize(self, event_id: str) -> dict | None:
        """아직 따로 저장되지 않은 반복 회차를 '개별 회차'로 만들어 둡니다."""
        master_id, _, stamp = event_id.rpartition("_")
        master = self.events.get(master_id)
        if not master_id or master is None or not master.get("recurrence"):
            return None
        original = _stamp_to_node(stamp, master)
        instance = {
            "id": event_id,
            "status": "confirmed",
            "recurringEventId": master_id,
            "originalStartTime": original,
            "summary": master.get("summary", ""),
            "start": dict(original),
            "end": _shift(original, _duration(master)),
        }
        for key in ("description", "location"):
            if master.get(key):
                instance[key] = master[key]
        self.events[event_id] = instance
        return instance

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return self._error(401, "authError")
        path = unquote(request.url.path).removeprefix("/calendar/v3")
        method = request.method
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else {}
        self.log.append((method, path))
        if self.fail is not None:
            forced = self.fail(request)
            if forced is not None:
                return forced

        if path == "/calendars" and method == "POST":
            calendar_id = f"new{len(self.calendars)}@group.calendar.google.com"
            self.calendars[calendar_id] = {"id": calendar_id, **body}
            self.books[calendar_id] = {}
            return httpx.Response(200, json=self.calendars[calendar_id])
        parts = path.strip("/").split("/")
        if parts[0] != "calendars" or len(parts) < 2:
            return self._error(404, "notFound")
        if parts[1] not in self.calendars:
            return self._error(404, "notFound")
        if len(parts) == 2:
            return httpx.Response(200, json=self.calendars[parts[1]])
        if parts[2] != "events":
            return self._error(404, "notFound")
        self._current = parts[1]
        try:
            return self._handle_events(request, parts, method, params, body)
        finally:
            self._current = self.calendar_id

    def _handle_events(
        self, request: httpx.Request, parts: list[str], method: str, params: dict, body: dict
    ) -> httpx.Response:
        if len(parts) == 3 and method == "GET":
            return self._list(params)
        if len(parts) == 3 and method == "POST":
            event_id = body.get("id")
            if event_id is None:
                self.next_id += 1
                event_id = f"g{self.next_id:04d}abc"
            elif not _EVENT_ID.fullmatch(event_id):
                return self._error(400, "invalid")
            if event_id in self.events:
                return self._error(409, "duplicate")
            if any(v is None for v in body.values()):
                return self._error(400, "invalid")
            event = {"status": "confirmed", "iCalUID": f"{event_id}@google.com", **body, "id": event_id}
            self.events[event_id] = self._touch(event)
            return httpx.Response(200, json=self._public(event))

        event_id = parts[3]
        if len(parts) == 5 and parts[4] == "instances" and method == "GET":
            master = self.events.get(event_id)
            if master is None or not master.get("recurrence"):
                return self._error(404, "notFound")
            original = params.get("originalStart", "")
            node = {"dateTime": original} if "T" in original else {"date": original}
            instance_id = f"{event_id}_{_node_to_stamp(node)}"
            stored = self.events.get(instance_id)
            item = self._public(stored) if stored else {"id": instance_id, "recurringEventId": event_id}
            return httpx.Response(200, json={"items": [item]})

        event = self.events.get(event_id)
        if method == "GET":
            if event is None:
                return self._error(404, "notFound")
            return httpx.Response(200, json=self._public(event))
        if event is None and method in ("PATCH", "DELETE"):
            event = self._materialize(event_id)
        if event is None:
            return self._error(404, "notFound")
        if "if-match" in request.headers and request.headers["if-match"] != event.get("etag"):
            return self._error(412, "conditionNotMet")
        if method == "PATCH":
            for key, value in body.items():
                if value is None:
                    event.pop(key, None)
                elif key in ("start", "end"):
                    merged = {**event.get(key, {}), **value}
                    event[key] = {k: v for k, v in merged.items() if v is not None}
                elif key == "extendedProperties":
                    private = {**event.get(key, {}).get("private", {}), **value.get("private", {})}
                    event[key] = {"private": private}
                else:
                    event[key] = value
            self._touch(event)
            return httpx.Response(200, json=self._public(event))
        if method == "DELETE":
            if event["status"] == "cancelled":
                return self._error(410, "deleted")
            event["status"] = "cancelled"
            self._touch(event)
            return httpx.Response(204)
        return self._error(405, "methodNotAllowed")

    def _list(self, params: dict) -> httpx.Response:
        token = params.get("syncToken")
        if token:
            if token in self.expired:
                return self._error(410, "fullSyncRequired")
            since = int(token.removeprefix("st-"))
            chosen = [e for e in self.events.values() if e["_rev"] > since]
        else:
            chosen = []
            for event in self.events.values():
                parent = event.get("recurringEventId")
                if parent:
                    if self.events[parent]["status"] != "cancelled":
                        chosen.append(event)
                elif event["status"] != "cancelled":
                    chosen.append(event)
        size = min(int(params.get("maxResults", 250)), self.page_limit)
        start = int(params.get("pageToken", 0))
        page = [self._public(e) for e in chosen[start : start + size]]
        payload: dict = {"items": page}
        if start + size < len(chosen):
            payload["nextPageToken"] = str(start + size)
        else:
            payload["nextSyncToken"] = f"st-{self.rev}"
        return httpx.Response(200, json=payload)
