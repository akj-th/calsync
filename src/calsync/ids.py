"""양쪽 일정의 고유 ID 를 서로 대응시키는 규칙.

짝을 찾는 기준은 항상 UID 입니다.
- 네이버에서 만든 일정: 네이버 UID 를 그대로 쓰고, 구글 ID 는 UID 로부터 계산합니다.
- 구글에서 만든 일정: 구글이 붙인 iCalUID(`구글ID@google.com`)를 네이버 UID 로 씁니다.

ID 를 계산으로 정하기 때문에, 상태 파일을 잃어버려도 같은 일정은 같은 ID·같은 경로로
가게 되어 중복이 생기지 않습니다.
"""

from __future__ import annotations

import hashlib
import re
from urllib.parse import quote, unquote, urlsplit

# 구글 캘린더에 저장해 두는 연결 정보의 이름
LINK_PROPERTY = "calsyncNaverUid"

# 구글 이벤트 ID 로 허용되는 문자(base32hex 소문자)와 길이
_GOOGLE_ID = re.compile(r"[a-v0-9]{5,1024}")


def google_id_for_uid(uid: str) -> str:
    """이 UID 의 일정이 구글에서 가져야 하는 이벤트 ID."""
    local, sep, domain = uid.rpartition("@")
    if sep and domain == "google.com" and _GOOGLE_ID.fullmatch(local):
        return local  # 원래 구글에서 만들어진 일정
    return "cs" + hashlib.sha1(uid.encode("utf-8")).hexdigest()


def uid_for_google_item(item: dict) -> str:
    """구글 이벤트가 네이버에서 가져야 하는 UID."""
    private = (item.get("extendedProperties") or {}).get("private") or {}
    linked = private.get(LINK_PROPERTY)
    # 구글에서 일정을 '복제'하면 연결 정보까지 복사될 수 있습니다. 우리가 만든
    # 원본(ID 가 UID 로부터 계산한 값과 같은 것)일 때만 연결 정보를 믿습니다.
    if linked and item.get("id") == google_id_for_uid(linked):
        return linked
    return item.get("iCalUID") or f"{item['id']}@google.com"


def needs_link(uid: str, google_id: str) -> bool:
    """구글 이벤트에 연결 정보(네이버 UID)를 적어 둬야 하는지.

    구글 ID 를 UID 로부터 계산해 만든 일정(= 네이버에서 온 일정)만 해당합니다.
    """
    return google_id == google_id_for_uid(uid) and uid != f"{google_id}@google.com"


def decoded_path(href: str | None) -> str:
    """네이버 경로의 비교용 표기: 호스트를 떼고 %xx 를 풀고 끝의 / 를 없앱니다."""
    return unquote(urlsplit(href or "").path).rstrip("/")


def resource_key(href: str) -> str:
    """상태 파일에 적고 요청에도 쓰는 네이버 일정 경로의 표준 표기.

    네이버는 같은 일정의 경로를 목록 조회에서는 `...%40naver.com.ics`, 단건 조회에서는
    `...@naver.com.ics` 로 다르게 돌려줍니다(실제 계정으로 확인). 그대로 쓰면 같은 일정을
    다른 일정으로 착각하므로, 조각마다 풀었다가 한 가지 방식으로 다시 인코딩합니다.
    """
    path = urlsplit(href).path
    return "/".join(quote(unquote(segment), safe="") for segment in path.split("/"))


def collection_of(href: str) -> str:
    """네이버 일정 경로가 속한 캘린더의 비교용 경로."""
    return unquote(resource_key(href).rsplit("/", 1)[0])


def naver_calendar_id(href: str) -> str:
    """네이버 캘린더의 고유 ID(경로의 마지막 조각). 캘린더 이름을 바꿔도 변하지 않습니다."""
    return decoded_path(href).rsplit("/", 1)[-1]


def naver_resource_name(uid: str) -> str:
    """네이버에 저장되는 파일 이름(URL 에 넣을 수 있게 인코딩한 형태).

    네이버는 어떤 경로로 올리든 일정을 항상 `UID.ics` 에 저장합니다(실제 계정으로 확인).
    그래서 같은 UID 를 두 번 올려도 일정이 두 개 생기지 않습니다.
    """
    return quote(uid, safe="") + ".ics"
