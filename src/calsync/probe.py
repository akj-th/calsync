"""네이버 CalDAV 연결 점검.

실제 계정으로 접속해서 동기화 설계에 필요한 사실을 확인합니다.
- 로그인이 되는지, 어떤 캘린더가 보이는지(공유 캘린더 포함), 쓰기 권한이 있는지
- 변경분만 받아오는 기능(sync-token, ctag)을 서버가 지원하는지
- 실제 일정들이 우리 변환기로 문제없이 변환되는지

읽기만 합니다. `--write-test` 를 줬을 때만 테스트 일정을 하나 만들었다가 지웁니다.
리포트에는 일정 제목·내용을 담지 않고 구조와 건수만 기록합니다.
"""

from __future__ import annotations

import json
import secrets
import time
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import httpx
from icalendar import Calendar

from .config import LOCAL_DIR, NaverConfig
from .dav import DavClient, DavError, sync_collection_body
from .google_convert import event_to_google, google_to_event
from .ics_convert import build_ics, parse_ics
from .ids import naver_resource_name
from .model import ConversionError, Core, content_hash, make_event
from .naver import (
    CalendarInfo,
    Naver,
    NaverError,
    decoded_path,
    discover,
    find_calendar,
    list_calendars,
)
from .timeutil import require_zone

REPORT_PATH = LOCAL_DIR / "probe-report.json"
_OK = (200, 201, 204)


class ProbeFailed(Exception):
    """점검을 더 진행할 수 없을 때. 메시지를 사용자에게 그대로 보여 줍니다."""


# ---------------------------------------------------------------- 일정 분석


def _start_style(component) -> str:
    prop = component.get("DTSTART")
    if prop is None:
        return "없음"
    try:
        value = prop.dt
    except Exception:  # noqa: BLE001
        return "해석 불가"
    if not isinstance(value, datetime):
        return "종일(DATE)"
    tzid = prop.params.get("TZID")
    if tzid:
        return f"TZID={tzid}"
    return "UTC(Z)" if value.tzinfo is not None else "시간대 없음"


def analyze(texts: list[str], default_tz: str) -> dict:
    """일정 원문들의 구조를 집계합니다. 제목·내용은 기록하지 않습니다."""
    stats = {
        "downloaded": len(texts),
        "converted": 0,
        "roundtrip_ics_ok": 0,
        "roundtrip_google_ok": 0,
        "recurring": 0,
        "with_overrides": 0,
        "with_last_modified": 0,
    }
    failures: Counter[str] = Counter()
    components: Counter[str] = Counter()
    properties: Counter[str] = Counter()
    start_styles: Counter[str] = Counter()
    rrule_shapes: Counter[str] = Counter()

    for text in texts:
        try:
            calendar = Calendar.from_ical(text)
            for component in calendar.walk():
                components[component.name] += 1
                if component.name != "VEVENT":
                    continue
                for key in component.keys():
                    properties[key] += 1
                start_styles[_start_style(component)] += 1
                rules = component.get("RRULE")
                if rules is None:
                    rules = []
                elif not isinstance(rules, list):
                    rules = [rules]
                for rule in rules:
                    # 값은 빼고 어떤 항목을 쓰는지만 기록(예: BYDAY+FREQ+UNTIL)
                    keys = rule.keys() if isinstance(rule, dict) else ["해석 불가"]
                    rrule_shapes["+".join(sorted(str(k).upper() for k in keys))] += 1
        except Exception:  # noqa: BLE001
            components["(읽기 실패)"] += 1

        try:
            parsed = parse_ics(text, default_tz)
        except ConversionError as exc:
            failures[str(exc)] += 1
            continue
        except Exception as exc:  # noqa: BLE001 - 예상 못 한 오류도 집계만 하고 계속
            failures[f"예상하지 못한 오류: {type(exc).__name__}"] += 1
            continue
        stats["converted"] += 1
        event = parsed.event
        stats["recurring"] += event.is_recurring
        stats["with_overrides"] += bool(event.overrides)
        stats["with_last_modified"] += "LAST-MODIFIED" in text.upper()
        digest = content_hash(event)
        try:
            rebuilt = parse_ics(build_ics(event, parsed.uid, base_ics=text), default_tz)
            stats["roundtrip_ics_ok"] += content_hash(rebuilt.event) == digest
        except Exception:  # noqa: BLE001
            pass
        try:
            plain = replace(event, overrides=())
            back = google_to_event(event_to_google(plain), default_tz=default_tz)
            stats["roundtrip_google_ok"] += content_hash(back) == content_hash(plain)
        except Exception:  # noqa: BLE001
            pass

    stats["failures"] = dict(failures.most_common())
    stats["components"] = dict(components.most_common())
    stats["event_properties"] = dict(properties.most_common())
    stats["start_styles"] = dict(start_styles.most_common())
    stats["rrule_shapes"] = dict(rrule_shapes.most_common())
    return stats


def inspect_calendar(naver: Naver, calendar: CalendarInfo, default_tz: str, sample: int) -> dict:
    result: dict = {}
    started = time.perf_counter()
    try:
        hrefs = list(naver.list_etags(calendar.href))
    except NaverError as exc:
        return {"list_error": str(exc)}
    result["item_count"] = len(hrefs)
    result["list_seconds"] = round(time.perf_counter() - started, 2)

    try:
        responses, token = naver.client.report(calendar.href, sync_collection_body(""))
        result["sync_collection"] = {"ok": True, "items": len(responses), "token": bool(token)}
    except DavError as exc:
        result["sync_collection"] = {"ok": False, "status": exc.status}

    chosen = hrefs if sample <= 0 else hrefs[:sample]
    if chosen:
        started = time.perf_counter()
        texts = naver.fetch(calendar.href, chosen)
        result["download_seconds"] = round(time.perf_counter() - started, 2)
        result["analysis"] = analyze(list(texts.values()), default_tz)
    return result


# ---------------------------------------------------------------- 쓰기 테스트


def write_test(naver: Naver, calendar: CalendarInfo, default_tz: str) -> dict:
    """테스트 일정을 만들고 → 읽고 → 고치고 → 지웁니다(2000-01-01, 알림 없음).

    네이버는 일정을 우리가 지정한 경로가 아니라 `UID.ics` 에 저장하므로, 저장된 위치는
    목록에서 직접 찾고, 지워졌는지도 목록으로 확인합니다.
    """
    client = naver.client
    token = secrets.token_hex(8)
    uid = f"calsyncprobe{token}@google.com"
    path = calendar.href.rstrip("/") + "/" + naver_resource_name(uid)
    zone = require_zone(default_tz)
    start = datetime(2000, 1, 1, 9, 0, tzinfo=zone)
    core = Core(
        summary="[calsync 연결 테스트] 자동으로 삭제됩니다",
        start=start,
        end=start + timedelta(hours=1),
        tzid=default_tz,
    )
    event = make_event(core)
    result: dict = {}

    def ours() -> dict[str, str]:
        """이 테스트가 만든 일정의 {경로: ETag}. 파일 이름에 테스트용 UID 가 들어 있습니다."""
        return {h: e for h, e in naver.list_etags(calendar.href).items() if token in decoded_path(h)}

    created = False
    try:
        response = client.put(path, build_ics(event, uid, google_id="probe" + token))
        result["create_status"] = response.status_code
        result["create_returns_etag"] = bool(response.headers.get("etag"))
        if response.status_code not in _OK:
            result["create_error"] = response.text[:200]
            return result
        created = True

        found = ours()
        result["located"] = bool(found)
        if not found:
            return result
        href, etag = next(iter(found.items()))
        result["stored_at_uid_path"] = decoded_path(href) == decoded_path(path)

        fetched = client.get(href)
        result["read_status"] = fetched.status_code
        if fetched.status_code != 200:
            return result
        parsed = parse_ics(fetched.text, default_tz)
        result["uid_kept"] = parsed.uid == uid
        result["custom_property_kept"] = parsed.google_id == "probe" + token
        result["timezone_kept"] = parsed.event.core.tzid == default_tz
        result["content_kept"] = content_hash(parsed.event) == content_hash(event)

        time.sleep(1.1)  # 네이버의 ETag 는 초 단위라, 같은 초에 고치면 구분되지 않습니다
        changed = make_event(replace(core, summary=core.summary + " (수정)"))
        updated = client.put(href, build_ics(changed, uid, base_ics=fetched.text), if_match=etag)
        result["update_status"] = updated.status_code
        after = naver.stat(href)
        result["etag_changed_after_update"] = bool(after) and after[1] != etag

        stale = client.put(href, build_ics(event, uid, base_ics=fetched.text), if_match=etag)
        result["stale_update_status"] = stale.status_code  # 412 면 동시 수정 감지 가능
    finally:
        if created:
            for href in ours():
                result["delete_status"] = client.delete(href).status_code
            result["cleaned_up"] = not ours()
    return result


# ---------------------------------------------------------------- 실행과 출력


def _yes_no(value: bool | None) -> str:
    return {True: "예", False: "아니오", None: "알 수 없음"}[value]


def _find_calendar(calendars: list[CalendarInfo], wanted: str) -> CalendarInfo:
    match = find_calendar(calendars, wanted)
    if match is None:
        names = ", ".join(f"{i}. {c.name}" for i, c in enumerate(calendars, 1))
        raise ProbeFailed(f"'{wanted}' 캘린더를 찾을 수 없습니다. 번호나 정확한 이름을 쓰세요: {names}")
    return match


def run_probe(
    config: NaverConfig,
    *,
    default_tz: str = "Asia/Seoul",
    write_target: str | None = None,
    sample: int = 0,
    say: Callable[[str], None] = print,
    transport: httpx.BaseTransport | None = None,
    report_path: Path | None = REPORT_PATH,
) -> dict:
    report: dict = {"server": config.url, "attempts": [], "calendars": []}
    with DavClient(config.url, config.user, config.password, transport=transport) as client:
        naver = Naver(client, config.user)
        say(f"[1/4] 접속 확인: {config.url}")
        try:
            principal, home = discover(client, config.user, report["attempts"])
        except NaverError as exc:
            raise ProbeFailed(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise ProbeFailed(f"서버에 연결할 수 없습니다: {type(exc).__name__}") from exc
        report["principal"], report["home"] = principal, home
        if not home:
            _save(report, report_path)
            raise ProbeFailed("로그인은 됐지만 캘린더 위치를 찾지 못했습니다. 리포트 파일을 확인해 주세요.")
        say("      로그인 성공")

        say("[2/4] 캘린더 목록")
        calendars = list_calendars(client, home, principal)
        if not calendars:
            _save(report, report_path)
            raise ProbeFailed("캘린더를 하나도 찾지 못했습니다. 리포트 파일을 확인해 주세요.")
        for index, calendar in enumerate(calendars, 1):
            kinds = "/".join(calendar.components) or "알 수 없음"
            say(
                f"      {index}. {calendar.name}  "
                f"[종류: {kinds} | 쓰기 가능: {_yes_no(calendar.can_write)} | "
                f"다른 사람 소유: {_yes_no(calendar.shared)}]"
            )
        # 없는 캘린더를 지정했으면 오래 걸리는 읽기 점검 전에 바로 알려 줍니다.
        target = _find_calendar(calendars, write_target) if write_target else None

        say("[3/4] 일정 읽기와 변환 점검" + (" (전체)" if sample <= 0 else f" (캘린더당 최대 {sample}건)"))
        for calendar in calendars:
            entry = asdict(calendar)
            if not calendar.holds_events:
                entry["skipped"] = "일정(VEVENT)을 담지 않는 캘린더"
                say(f"      - {calendar.name}: 일정 캘린더가 아니라 건너뜀")
            else:
                entry.update(inspect_calendar(naver, calendar, default_tz, sample))
                _say_calendar(say, calendar, entry)
            report["calendars"].append(entry)

        if target is not None:
            say(f"[4/4] 쓰기 테스트: {target.name} (2000-01-01 에 테스트 일정을 만들었다가 지웁니다)")
            outcome = write_test(naver, target, default_tz)
            report["write_test"] = {"calendar": target.name, **outcome}
            _say_write_test(say, outcome)
        else:
            say("[4/4] 쓰기 테스트: 건너뜀 (--write-test 번호 를 주면 실행. 예: --write-test 2)")

    _save(report, report_path)
    if report_path:
        say(f"\n리포트 저장: {report_path}")
    return report


def _say_calendar(say: Callable[[str], None], calendar: CalendarInfo, entry: dict) -> None:
    if "list_error" in entry:
        say(f"      - {calendar.name}: 목록을 읽지 못함 ({entry['list_error']})")
        return
    sync = entry.get("sync_collection", {})
    say(
        f"      - {calendar.name}: 일정 {entry['item_count']}건, 목록 조회 {entry['list_seconds']}초, "
        f"변경분 조회(sync-token) {'지원' if sync.get('ok') else '미지원'}, "
        f"ctag {'있음' if calendar.has_ctag else '없음'}"
    )
    analysis = entry.get("analysis")
    if not analysis:
        return
    say(
        f"        변환 성공 {analysis['converted']}/{analysis['downloaded']}건 "
        f"(반복 일정 {analysis['recurring']}건, 개별 회차 수정 포함 {analysis['with_overrides']}건)"
    )
    say(
        f"        왕복 변환 일치: 네이버 형식 {analysis['roundtrip_ics_ok']}건, "
        f"구글 형식 {analysis['roundtrip_google_ok']}건"
    )
    for reason, count in analysis["failures"].items():
        say(f"        변환 실패 {count}건: {reason}")


def _say_write_test(say: Callable[[str], None], outcome: dict) -> None:
    def line(label: str, ok: bool | None, detail: str = "") -> None:
        mark = {True: "성공", False: "실패", None: "확인 불가"}[ok]
        say(f"      - {label}: {mark}{(' ' + detail) if detail else ''}")

    created = outcome.get("create_status") in _OK
    line("일정 생성", created, f"(HTTP {outcome.get('create_status')})")
    if not created:
        return
    line("저장된 위치 찾기", outcome.get("located"))
    if outcome.get("located"):
        line("다시 읽기", outcome.get("read_status") == 200, f"(HTTP {outcome.get('read_status')})")
    if outcome.get("read_status") == 200:
        line("내용 보존(제목·시간·시간대)", bool(outcome.get("content_kept") and outcome.get("timezone_kept")))
        line("UID 보존", outcome.get("uid_kept"))
        line("연결 정보(사용자 속성) 보존", outcome.get("custom_property_kept"))
        line("수정", outcome.get("update_status") in _OK, f"(HTTP {outcome.get('update_status')})")
        line("동시 수정 감지", outcome.get("stale_update_status") == 412, f"(HTTP {outcome.get('stale_update_status')})")
    line("테스트 일정 삭제(목록에서 사라졌는지 확인)", outcome.get("cleaned_up"))
    if not outcome.get("cleaned_up"):
        say("        ※ 2000-01-01 의 '[calsync 연결 테스트]' 일정이 남아 있으면 직접 지워 주세요.")


def _save(report: dict, path: Path | None) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
