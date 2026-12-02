"""일정을 목록으로 보고 골라서 지우는 화면.

`calsync review` 를 실행하면 이 컴퓨터에서만 열리는 작은 웹 페이지가 뜹니다. 네이버의 모든
일정을 표로 보여 주고, 체크한 일정을 네이버에서 지운 뒤 구글 쪽 짝 일정도 함께 지웁니다.

안전을 위한 원칙
- 페이지는 127.0.0.1(이 컴퓨터)에서만 열리고, 주소에 들어 있는 일회용 열쇠가 있어야 동작합니다.
- 지우기 전에 일정 원문을 `.calsync/trash/<시각>/` 에 보관합니다(되살릴 수 있게).
- 화면을 연 뒤에 누군가 고친 일정은 지우지 않습니다.
- 쓰기 권한이 없는 캘린더의 일정은 지울 수 없습니다.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from .config import LOCAL_DIR, SyncSettings
from .engine import select_calendars, sync_all
from .google_api import GoogleCalendar
from .ics_convert import parse_ics, uid_of
from .ids import decoded_path, naver_calendar_id
from .model import ConversionError, Event
from .naver import CalendarInfo, Naver
from .planner import Op, Side
from .state import FileStateStore

TRASH_DIR = LOCAL_DIR / "trash"
_PAGE = Path(__file__).with_name("review.html")
_WEEKDAYS = "월화수목금토일"
_FREQ = {"DAILY": ("매일", "일"), "WEEKLY": ("매주", "주"), "MONTHLY": ("매월", "개월"), "YEARLY": ("매년", "년")}


def describe_repeat(event: Event) -> str:
    """반복 일정이면 '매주' 같은 짧은 설명, 아니면 빈 글자."""
    if not event.is_recurring:
        return ""
    for rule in event.rrules:
        parts = dict(part.split("=", 1) for part in rule.split(";") if "=" in part)
        every, unit = _FREQ.get(parts.get("FREQ", ""), ("반복", ""))
        interval = parts.get("INTERVAL", "1")
        return f"{interval}{unit}마다" if unit and interval != "1" else every
    return "반복"


def _when(event: Event) -> tuple[str, str, str]:
    """(정렬용 값, 날짜 표시, 시간 표시)"""
    core = event.core
    start = core.start
    day = f"{start:%Y-%m-%d} ({_WEEKDAYS[start.weekday()]})"
    if core.all_day:
        days = (core.end - core.start).days
        return f"{start:%Y-%m-%d}T00:00", day, "종일" if days <= 1 else f"{days}일간"
    end = core.end
    same_day = start.date() == end.date()
    clock = f"{start:%H:%M}–{end:%H:%M}" if same_day else f"{start:%H:%M}– {end:%m-%d %H:%M}"
    return f"{start:%Y-%m-%dT%H:%M}", day, clock


def _row(href: str, etag: str, text: str | None, calendar_index: int, default_tz: str) -> dict:
    row = {"id": href, "cal": calendar_index, "etag": etag, "title": "", "sort": "", "day": "", "time": "",
           "repeat": "", "place": "", "memo": "", "note": ""}
    try:
        if text is None:
            raise ConversionError("내려받지 못한 일정")
        event = parse_ics(text, default_tz).event
    except ConversionError as exc:
        found = re.search(r"^SUMMARY[^:\r\n]*:(.*)$", text or "", re.M)
        row["title"] = found.group(1).strip() if found else ""
        row["note"] = f"내용을 읽을 수 없는 일정: {exc}"
        return row
    except Exception as exc:  # noqa: BLE001 - 한 건의 오류로 목록 전체가 멈추지 않게
        row["note"] = f"내용을 읽을 수 없는 일정({type(exc).__name__})"
        return row
    core = event.core
    row["sort"], row["day"], row["time"] = _when(event)
    row.update(
        title=core.summary,
        repeat=describe_repeat(event),
        place=core.location,
        memo=core.description[:200],
    )
    # 여러 캘린더에 똑같이 들어 있는 일정을 찾기 위한 표시(제목·시작·끝이 같으면 같은 값)
    row["same"] = f"{core.summary}|{row['sort']}|{core.end.isoformat()}|{int(core.all_day)}"
    return row


def _safe_name(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", text).strip("_")[:60] or "calendar"


class Review:
    """목록을 읽고, 고른 일정을 지우는 일을 맡습니다(웹 서버와는 별개로 시험할 수 있게 분리)."""

    def __init__(
        self,
        naver: Naver,
        open_google: Callable[[str], GoogleCalendar] | None,
        store: FileStateStore,
        settings: SyncSettings,
        mapping: dict[str, str],
        *,
        trash_dir: Path = TRASH_DIR,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.naver, self.open_google, self.store = naver, open_google, store
        self.settings, self.mapping, self.trash_dir, self.now = settings, mapping, trash_dir, now
        self.calendars: list[CalendarInfo] = []
        self.rows: list[dict] = []
        self.texts: dict[str, str] = {}
        self._lock = threading.Lock()
        self.loaded_at = 0.0
        self.status: dict = {"state": "idle", "message": "", "done": 0, "total": 0}

    # 읽기 ------------------------------------------------------------

    def load(self) -> None:
        calendars = select_calendars(self.naver, self.settings)
        rows: list[dict] = []
        texts: dict[str, str] = {}
        for index, calendar in enumerate(calendars):
            etags = self.naver.list_etags(calendar.href)
            fetched = self.naver.fetch(calendar.href, list(etags)) if etags else {}
            texts.update(fetched)
            for href, etag in etags.items():
                rows.append(_row(href, etag, fetched.get(href), index, self.settings.timezone))
        # 제목·시작·끝이 같은 일정끼리 같은 묶음 번호를 줍니다(여러 캘린더에 겹친 일정 찾기용).
        groups: dict[str, list[dict]] = {}
        for row in rows:
            key = row.pop("same", "")
            if key:
                groups.setdefault(key, []).append(row)
        for number, members in enumerate(groups.values()):
            for row in members:
                row["group"], row["copies"] = number, len(members)
        for row in rows:
            row.setdefault("group", -1)
            row.setdefault("copies", 1)
        rows.sort(key=lambda r: (r["sort"], r["title"], r["cal"]))
        self.calendars, self.rows, self.texts = calendars, rows, texts
        self.loaded_at = time.monotonic()

    def refresh_if_stale(self, max_age: float = 15.0) -> None:
        """목록을 읽은 지 오래됐으면 네이버에서 다시 읽습니다(브라우저에서 새로고침했을 때)."""
        if self._lock.locked():
            return  # 지우는 중에는 건드리지 않습니다
        if time.monotonic() - self.loaded_at > max_age:
            self.load()

    def payload(self) -> dict:
        totals: dict[int, int] = {}
        for row in self.rows:
            totals[row["cal"]] = totals.get(row["cal"], 0) + 1
        return {
            "calendars": [
                {
                    "name": calendar.name,
                    "count": totals.get(index, 0),
                    "shared": bool(calendar.shared),
                    "readonly": calendar.can_write is False,
                    "linked": naver_calendar_id(calendar.href) in self.mapping,
                }
                for index, calendar in enumerate(self.calendars)
            ],
            "rows": [{k: v for k, v in row.items() if k != "etag"} for row in self.rows],
        }

    # 지우기 ----------------------------------------------------------

    def start_delete(self, ids: list[str]) -> bool:
        """지우기를 시작합니다. 이미 진행 중이면 False."""
        if not self._lock.acquire(blocking=False):
            return False
        self.status = {"state": "running", "message": "지우는 중…", "done": 0, "total": len(ids)}
        threading.Thread(target=self._run_delete, args=(list(ids),), daemon=True).start()
        return True

    def _run_delete(self, ids: list[str]) -> None:
        try:
            result = self.delete(ids)
            self.status = {"state": "done", "done": result["deleted"], "total": len(ids), **result}
        except Exception as exc:  # noqa: BLE001 - 화면에 이유를 보여 주기 위해
            self.status = {
                "state": "error",
                "message": f"지우는 중 문제가 생겼습니다: {exc}",
                "done": self.status.get("done", 0),
                "total": len(ids),
            }
        finally:
            self._lock.release()

    def delete(self, ids: list[str]) -> dict:
        """고른 일정을 네이버에서 지우고, 구글의 짝 일정과 기록도 맞춥니다."""
        known = {row["id"]: row for row in self.rows}
        chosen = [known[i] for i in dict.fromkeys(ids) if i in known]
        stamp = self.now().astimezone().strftime("%Y%m%d-%H%M%S")
        trash = self.trash_dir / stamp

        deleted = changed = refused = 0
        left: list[str] = []
        touched: list[CalendarInfo] = []
        for index, calendar in enumerate(self.calendars):
            mine = [row for row in chosen if row["cal"] == index]
            if not mine:
                continue
            if calendar.can_write is False:
                refused += len(mine)
                continue
            current = self.naver.list_etags(calendar.href)
            attempted: list[str] = []
            for row in mine:
                href = row["id"]
                if href not in current:
                    deleted += 1  # 이미 없음
                elif current[href] != row["etag"]:
                    changed += 1  # 화면을 연 뒤에 누군가 고친 일정: 지우지 않음
                else:
                    self._keep_copy(trash, calendar, href)
                    self.naver.client.delete(href)
                    attempted.append(href)
                self.status["done"] = self.status.get("done", 0) + 1
            # 네이버는 삭제 요청에 늘 '성공'이라고 답하므로, 목록으로 실제 결과를 확인합니다.
            remaining = self.naver.list_etags(calendar.href) if attempted else {}
            for href in attempted:
                if href in remaining:
                    left.append(href)
                else:
                    deleted += 1
            touched.append(calendar)

        google_deleted, google_note = self._settle_google(touched)
        self.load()
        parts = [f"네이버에서 {deleted}건을 지웠습니다."]
        if google_deleted:
            parts.append(f"구글에서도 짝 일정 {google_deleted}건을 지웠습니다.")
        if google_note:
            parts.append(google_note)
        if changed:
            parts.append(f"{changed}건은 화면을 연 뒤에 내용이 바뀌어 지우지 않았습니다.")
        if refused:
            parts.append(f"{refused}건은 쓰기 권한이 없는 캘린더라 지울 수 없습니다.")
        if left:
            parts.append(f"{len(left)}건은 지워지지 않았습니다. 잠시 뒤 다시 시도해 주세요.")
        if trash.exists():
            parts.append(f"지운 일정의 원본은 {trash} 에 보관했습니다.")
        return {
            "deleted": deleted,
            "google_deleted": google_deleted,
            "changed": changed,
            "refused": refused,
            "failed": len(left),
            "trash": str(trash) if trash.exists() else "",
            "message": " ".join(parts),
        }

    def _keep_copy(self, trash: Path, calendar: CalendarInfo, href: str) -> None:
        text = self.texts.get(href) or self.naver.get(href)
        if text is None:
            return
        folder = trash / _safe_name(calendar.name)
        folder.mkdir(parents=True, exist_ok=True)
        name = _safe_name(uid_of(text) or decoded_path(href).rsplit("/", 1)[-1])
        target = folder / f"{name}.ics"
        number = 1
        while target.exists():
            number += 1
            target = folder / f"{name}-{number}.ics"
        # 캘린더 파일의 표준 줄바꿈(CRLF)으로 맞춰 저장합니다. 다른 앱에서 그대로 가져올 수 있습니다.
        target.write_bytes(("\r\n".join(text.splitlines()) + "\r\n").encode("utf-8"))

    def _settle_google(self, touched: list[CalendarInfo]) -> tuple[int, str]:
        """방금 네이버에서 지운 일정의 구글 쪽 짝을 지우고 기록을 맞춥니다."""
        linked = [c for c in touched if naver_calendar_id(c.href) in self.mapping]
        if not linked:
            return 0, ""
        if self.open_google is None:
            return 0, "구글 쪽은 다음 동기화 때 지워집니다."
        self.status["message"] = "구글 캘린더에서도 지우는 중…"
        outcomes = sync_all(
            self.naver,
            self.open_google,
            self.store,
            replace(self.settings, calendars=tuple(c.name for c in linked)),
            self.mapping,
            say=lambda line: None,
            allow_deletes=True,  # 사용자가 방금 직접 고른 삭제이므로 대량 삭제 안전장치를 풀어 줍니다
        )
        removed = sum(
            1
            for outcome in outcomes
            for action in outcome.done
            if action.op is Op.DELETE and action.target is Side.GOOGLE
        )
        if all(outcome.ok for outcome in outcomes):
            return removed, ""
        return removed, "구글 쪽 반영 중 일부가 실패했습니다. 다음 동기화 때 다시 시도합니다."


# ---------------------------------------------------------------- 웹 서버


def make_server(review: Review, *, port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    """(서버, 열쇠가 들어 있는 주소) 를 만듭니다. 127.0.0.1 에서만 듣습니다."""
    token = secrets.token_urlsafe(24)
    page = _PAGE.read_text(encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: dict) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _allowed(self) -> bool:
            # 다른 웹 페이지가 이 컴퓨터의 서버를 몰래 부르지 못하게, 주소와 열쇠를 모두 확인합니다.
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                return False
            given = self.headers.get("X-Calsync-Token") or parse_qs(urlsplit(self.path).query).get("k", [""])[0]
            return secrets.compare_digest(given, token)

        def do_GET(self) -> None:  # noqa: N802 - 표준 라이브러리가 정한 이름
            path = urlsplit(self.path).path
            if not self._allowed():
                self._send(403, "이 주소로는 열 수 없습니다.".encode("utf-8"), "text/plain; charset=utf-8")
            elif path == "/":
                # 브라우저에서 창을 새로고침하면 최신 목록이 보이도록, 오래된 목록은 다시 읽습니다.
                try:
                    review.refresh_if_stale()
                except Exception:  # noqa: BLE001 - 다시 읽기에 실패해도 화면은 열어 줍니다
                    pass
                self._send(200, page.replace("__TOKEN__", token).encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/events":
                self._json(200, review.payload())
            elif path == "/api/status":
                self._json(200, review.status)
            else:
                self._send(404, b"", "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if not self._allowed():
                self._send(403, b"", "text/plain")
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = {}
            if path == "/api/delete":
                ids = [i for i in body.get("ids", []) if isinstance(i, str)]
                if not ids:
                    self._json(400, {"error": "고른 일정이 없습니다."})
                elif review.start_delete(ids):
                    self._json(202, {"ok": True})
                else:
                    self._json(409, {"error": "이미 지우는 중입니다."})
            elif path == "/api/reload":
                review.load()
                self._json(200, {"ok": True})
            elif path == "/api/quit":
                self._json(200, {"ok": True})
                threading.Thread(target=server.shutdown, daemon=True).start()
            else:
                self._send(404, b"", "text/plain")

        def log_message(self, *args: object) -> None:  # 터미널에 접속 기록을 찍지 않음
            return

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    return server, f"http://127.0.0.1:{server.server_address[1]}/?k={token}"
