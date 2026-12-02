"""구글 로그인(OAuth 2.0, 데스크톱 앱 방식)과 접근 토큰 갱신.

- `login()` : 처음 한 번, 브라우저로 로그인해 "리프레시 토큰"을 받습니다.
- `refresh_access_token()` : 동기화할 때마다 리프레시 토큰으로 1시간짜리 접근 토큰을
  새로 받습니다. 그래서 사람이 다시 로그인하지 않아도 자동 실행이 끊기지 않습니다.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .config import GoogleConfig
from .google_api import SCOPE, GoogleError

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"

_DONE_PAGE = (
    "<!doctype html><meta charset='utf-8'><title>calsync</title>"
    "<body style='font-family:sans-serif;margin:3em'>"
    "<h2>{title}</h2><p>{body}</p></body>"
)


class GoogleAuthError(GoogleError):
    """로그인·토큰 문제. 메시지에 해결 방법을 담습니다."""


def make_pkce() -> tuple[str, str]:
    """(code_verifier, code_challenge). 로그인 응답을 가로채도 쓸 수 없게 하는 장치입니다."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def authorization_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    query = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",  # 리프레시 토큰을 받기 위해
        "prompt": "consent",  # 다시 로그인해도 리프레시 토큰이 항상 나오게
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return AUTH_URL + "?" + urlencode(query)


def _token_request(data: dict, transport: httpx.BaseTransport | None) -> dict:
    try:
        with httpx.Client(timeout=30.0, transport=transport) as http:
            response = http.post(TOKEN_URL, data=data)
    except httpx.HTTPError as exc:
        raise GoogleAuthError(f"구글 로그인 서버에 연결할 수 없습니다({type(exc).__name__}).") from exc
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if response.status_code == 200 and payload.get("access_token"):
        return payload
    error = str(payload.get("error", ""))
    if error == "invalid_grant":
        raise GoogleAuthError(
            "구글 로그인 정보가 만료됐거나 취소됐습니다.\n"
            "`uv run calsync auth` 를 다시 실행해 새로 로그인하세요.\n"
            "(GitHub 에서 자동 실행 중이라면, 새로 받은 GOOGLE_REFRESH_TOKEN 값을 "
            "저장소 Secrets 에도 다시 넣어야 합니다.)",
            response.status_code,
            error,
        )
    if error in ("invalid_client", "unauthorized_client"):
        raise GoogleAuthError(
            "GOOGLE_CLIENT_ID 또는 GOOGLE_CLIENT_SECRET 값이 올바르지 않습니다. "
            "Google Cloud Console 의 값과 .env 를 비교해 주세요.",
            response.status_code,
            error,
        )
    raise GoogleAuthError(
        f"구글 토큰을 받지 못했습니다(HTTP {response.status_code} {error}).",
        response.status_code,
        error,
    )


def refresh_access_token(
    config: GoogleConfig, *, transport: httpx.BaseTransport | None = None
) -> str:
    """리프레시 토큰으로 새 접근 토큰을 받습니다."""
    payload = _token_request(
        {
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "refresh_token": config.refresh_token,
            "grant_type": "refresh_token",
        },
        transport,
    )
    return payload["access_token"]


def exchange_code(
    config: GoogleConfig,
    code: str,
    verifier: str,
    redirect_uri: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    """로그인 직후 받은 일회용 코드를 토큰으로 바꿉니다."""
    payload = _token_request(
        {
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
        transport,
    )
    if SCOPE not in str(payload.get("scope", SCOPE)).split():
        raise GoogleAuthError(
            "로그인은 됐지만 캘린더 권한이 허용되지 않았습니다. 다시 실행해서, 동의 화면의 "
            "캘린더 관련 항목을 체크한 뒤 계속을 눌러 주세요."
        )
    if not payload.get("refresh_token"):
        raise GoogleAuthError(
            "구글이 리프레시 토큰을 주지 않았습니다. https://myaccount.google.com/permissions "
            "에서 calsync 의 접근 권한을 삭제한 뒤 다시 실행해 주세요."
        )
    return payload


def _wait_for_redirect(server: HTTPServer, state: str, timeout: float) -> str:
    """브라우저가 로그인 결과를 들고 돌아올 때까지 기다렸다가 일회용 코드를 돌려줍니다."""
    outcome: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - 표준 라이브러리가 정한 이름
            query = parse_qs(urlsplit(self.path).query)
            if "code" not in query and "error" not in query:
                self.send_response(204)  # 파비콘 등 관계없는 요청
                self.end_headers()
                return
            if query.get("state", [""])[0] != state:
                outcome["error"] = "state_mismatch"
            elif "error" in query:
                outcome["error"] = query["error"][0]
            else:
                outcome["code"] = query["code"][0]
            ok = "code" in outcome
            page = _DONE_PAGE.format(
                title="로그인이 끝났습니다" if ok else "로그인을 마치지 못했습니다",
                body="이 창을 닫고 VS Code 로 돌아가세요."
                if ok
                else "VS Code 터미널의 안내를 확인해 주세요.",
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *args: object) -> None:  # 터미널에 접속 기록을 찍지 않음
            return

    server.RequestHandlerClass = Handler
    deadline = time.monotonic() + timeout
    while not outcome and time.monotonic() < deadline:
        server.timeout = max(0.1, min(1.0, deadline - time.monotonic()))
        server.handle_request()
    if "code" in outcome:
        return outcome["code"]
    if outcome.get("error") == "access_denied":
        raise GoogleAuthError("동의 화면에서 취소를 눌러 로그인이 중단됐습니다. 다시 실행해 주세요.")
    if outcome.get("error"):
        raise GoogleAuthError(f"구글 로그인이 실패했습니다({outcome['error']}).")
    raise GoogleAuthError("로그인을 기다리다 시간이 초과됐습니다. 다시 실행해 주세요.")


def login(
    config: GoogleConfig,
    *,
    say: Callable[[str], None] = print,
    open_browser: Callable[[str], object] = webbrowser.open,
    timeout: float = 300.0,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    """브라우저 로그인을 진행하고 토큰 응답(refresh_token, access_token 포함)을 돌려줍니다."""
    verifier, challenge = make_pkce()
    state = secrets.token_urlsafe(16)
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    try:
        redirect_uri = f"http://127.0.0.1:{server.server_address[1]}"
        url = authorization_url(config.client_id, redirect_uri, state, challenge)
        say("브라우저에서 구글 로그인 창을 엽니다. 캘린더를 쓰는 회사 계정으로 로그인하세요.")
        say("창이 열리지 않으면 아래 주소를 브라우저 주소창에 붙여 넣으세요.\n")
        say(url + "\n")
        try:
            open_browser(url)
        except Exception:  # noqa: BLE001 - 브라우저를 못 열어도 주소로 진행할 수 있음
            pass
        code = _wait_for_redirect(server, state, timeout)
    finally:
        server.server_close()
    return exchange_code(config, code, verifier, redirect_uri, transport=transport)
