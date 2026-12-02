"""CalDAV(네이버 캘린더) 서버와 주고받는 저수준 요청.

동기화에는 ETag 와 조건부 요청(If-Match)을 정확히 다뤄야 해서, 범용 라이브러리
대신 필요한 요청 몇 가지(PROPFIND, REPORT, GET, PUT, DELETE)만 직접 구현합니다.
"""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import unquote, urljoin, urlsplit
from xml.sax.saxutils import escape

import httpx

# 일시적일 수 있는 응답과, 다시 보내기 전에 쉬는 시간(초)
_RETRY_STATUS = {401, 429, 500, 502, 503, 504}
_RETRY_WAITS = (1.0, 3.0)

DAV = "DAV:"
CALDAV = "urn:ietf:params:xml:ns:caldav"
CALSERVER = "http://calendarserver.org/ns/"
APPLE = "http://apple.com/ns/ical/"

_XMLNS = (
    f'xmlns:d="{DAV}" xmlns:c="{CALDAV}" xmlns:cs="{CALSERVER}" xmlns:ic="{APPLE}"'
)


def tag(namespace: str, name: str) -> str:
    return f"{{{namespace}}}{name}"


class DavError(Exception):
    def __init__(self, method: str, url: str, status: int, detail: str = "") -> None:
        self.method, self.url, self.status, self.detail = method, url, status, detail
        super().__init__(f"{method} {url} → HTTP {status} {detail}".strip())


@dataclass
class DavResponse:
    """multistatus 응답 안의 항목 하나."""

    href: str  # 서버가 준 경로(인코딩된 그대로)
    status: int | None = None  # 항목 자체의 상태(예: 삭제됨 404)
    props: dict[str, ET.Element] = field(default_factory=dict)  # 성공한 속성만

    @property
    def path(self) -> str:
        """비교용 경로(디코딩, 호스트 제외)."""
        return unquote(urlsplit(self.href).path)

    def text(self, namespace: str, name: str) -> str | None:
        element = self.props.get(tag(namespace, name))
        if element is None or element.text is None:
            return None
        return element.text.strip()

    def child_names(self, namespace: str, name: str) -> list[str]:
        """속성 아래에 있는 모든 하위 태그 이름(네임스페이스 제외)."""
        element = self.props.get(tag(namespace, name))
        if element is None:
            return []
        return [child.tag.split("}")[-1] for child in element.iter() if child is not element]


def _status_code(text: str | None) -> int | None:
    # 예: "HTTP/1.1 200 OK"
    parts = (text or "").split()
    return int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None


def parse_multistatus(xml_text: str) -> tuple[list[DavResponse], str | None]:
    """207 Multi-Status 본문을 (항목 목록, sync-token) 으로 풉니다."""
    root = ET.fromstring(xml_text)
    responses: list[DavResponse] = []
    for node in root.findall(tag(DAV, "response")):
        href = (node.findtext(tag(DAV, "href")) or "").strip()
        response = DavResponse(href=href, status=_status_code(node.findtext(tag(DAV, "status"))))
        for propstat in node.findall(tag(DAV, "propstat")):
            code = _status_code(propstat.findtext(tag(DAV, "status")))
            if code is not None and code != 200:
                continue
            prop = propstat.find(tag(DAV, "prop"))
            if prop is not None:
                for child in prop:
                    response.props[child.tag] = child
        responses.append(response)
    token = root.findtext(tag(DAV, "sync-token"))
    return responses, (token.strip() if token else None)


def propfind_body(*props: str) -> str:
    """props 는 'd:displayname' 처럼 접두어를 붙여 줍니다."""
    inner = "".join(f"<{p}/>" for p in props)
    return f'<?xml version="1.0" encoding="utf-8"?><d:propfind {_XMLNS}><d:prop>{inner}</d:prop></d:propfind>'


def sync_collection_body(token: str = "") -> str:
    return (
        f'<?xml version="1.0" encoding="utf-8"?><d:sync-collection {_XMLNS}>'
        f"<d:sync-token>{escape(token)}</d:sync-token><d:sync-level>1</d:sync-level>"
        "<d:prop><d:getetag/></d:prop></d:sync-collection>"
    )


def multiget_body(hrefs: list[str]) -> str:
    items = "".join(f"<d:href>{escape(h)}</d:href>" for h in hrefs)
    return (
        f'<?xml version="1.0" encoding="utf-8"?><c:calendar-multiget {_XMLNS}>'
        f"<d:prop><d:getetag/><c:calendar-data/></d:prop>{items}</c:calendar-multiget>"
    )


class DavClient:
    def __init__(
        self,
        base_url: str,
        user: str,
        password: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))
        self._http = httpx.Client(
            auth=(user, password),
            timeout=timeout,
            headers={"User-Agent": "calsync/0.1"},
            follow_redirects=False,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "DavClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def url(self, path: str) -> str:
        return urljoin(self.base_url + "/", path)

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: str | None = None,
    ) -> httpx.Response:
        """요청을 보냅니다. 리다이렉트는 같은 방식(메서드)으로 직접 따라갑니다.

        네이버는 가끔 멀쩡한 요청에 401(로그인 실패)이나 5xx 를 한 번씩 돌려줍니다(일정 921건을
        올리는 동안 1번 관찰). 그래서 이런 응답은 잠깐 쉬었다가 두 번까지 다시 보냅니다.
        """
        url = self.url(path)
        content = body.encode("utf-8") if body is not None else None
        response = None
        for attempt in range(len(_RETRY_WAITS) + 1):
            for _ in range(5):
                response = self._http.request(method, url, headers=headers, content=content)
                location = response.headers.get("location")
                if response.status_code in (301, 302, 303, 307, 308) and location:
                    url = urljoin(url, location)
                    continue
                break
            if response.status_code not in _RETRY_STATUS or attempt == len(_RETRY_WAITS):
                break
            self._sleep(_RETRY_WAITS[attempt])
        return response

    def _multistatus(
        self, method: str, path: str, body: str, depth: int
    ) -> tuple[list[DavResponse], str | None]:
        response = self.request(
            method,
            path,
            headers={"Depth": str(depth), "Content-Type": "application/xml; charset=utf-8"},
            body=body,
        )
        if response.status_code != 207:
            raise DavError(method, path, response.status_code, response.text[:200])
        try:
            return parse_multistatus(response.text)
        except ET.ParseError as exc:
            raise DavError(method, path, response.status_code, "응답 XML 을 읽을 수 없습니다") from exc

    def propfind(self, path: str, props: list[str], depth: int = 0) -> list[DavResponse]:
        return self._multistatus("PROPFIND", path, propfind_body(*props), depth)[0]

    def report(self, path: str, body: str, depth: int = 1) -> tuple[list[DavResponse], str | None]:
        return self._multistatus("REPORT", path, body, depth)

    def get(self, path: str) -> httpx.Response:
        return self.request("GET", path)

    def put(
        self,
        path: str,
        ics: str,
        *,
        if_match: str | None = None,
        only_if_new: bool = False,
    ) -> httpx.Response:
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if if_match:
            headers["If-Match"] = if_match
        if only_if_new:
            headers["If-None-Match"] = "*"
        return self.request("PUT", path, headers=headers, body=ics)

    def delete(self, path: str, *, if_match: str | None = None) -> httpx.Response:
        return self.request("DELETE", path, headers={"If-Match": if_match} if if_match else None)
