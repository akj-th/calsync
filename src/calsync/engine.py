"""동기화 한 번의 전체 흐름.

    양쪽 읽기 → 계획 세우기 → (dry-run 이면 여기까지) → 반영 → 상태 저장

안전을 위한 원칙
- 쓰기 직전에 "우리가 본 그 버전이 맞는지" 확인하고, 그 사이 바뀌었으면 건드리지 않습니다.
- 쓴 뒤에는 서버가 새로 매긴 버전(ETag)을 기록합니다. 그래야 우리가 쓴 것을 다음
  실행에서 "누군가 고쳤다"로 착각하지 않습니다.
- 한 건이 실패해도 나머지는 계속합니다. 실패한 건은 다음 실행에서 다시 판단합니다.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable

import httpx

from .config import SyncSettings
from .google_api import AlreadyExists, GoogleCalendar, GoogleError, GoogleStale, SyncTokenExpired
from .google_convert import (
    event_to_google,
    exception_start,
    google_modified,
    google_to_event,
    instance_id,
    occurrence_body,
    override_bodies,
    without_nulls,
)
from .ics_convert import build_ics, parse_ics, uid_of
from .ids import (
    collection_of,
    decoded_path,
    google_id_for_uid,
    naver_calendar_id,
    needs_link,
    uid_for_google_item,
)
from .model import ConversionError, Event, content_hash, when_key
from .naver import CalendarInfo, Naver, NaverError, Stale, find_calendar
from .planner import Action, Op, Pair, Plan, Policy, Side, SideDelta, SideItem, make_plan
from .state import FileStateStore, SectionStore, State

_NO_LIMIT = 10**9
_OP_LABEL = {Op.CREATE: "추가", Op.UPDATE: "수정", Op.DELETE: "삭제"}
_AMBIGUOUS_NAMES = {"내 캘린더", "캘린더", "기본 캘린더"}


class SyncError(Exception):
    """동기화를 시작할 수 없을 때(설정·상태 문제).

    `detail` 에는 캘린더 이름처럼 공개된 실행 기록에 남기면 안 되는 내용을 따로 담습니다.
    """

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


@dataclass
class Outcome:
    """캘린더 한 쌍(네이버 하나 ↔ 구글 하나)을 동기화한 결과."""

    plan: Plan
    dry_run: bool
    done: list[Action] = field(default_factory=list)
    failed: list[tuple[Action, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None  # 이 캘린더를 아예 진행하지 못한 이유

    @property
    def ok(self) -> bool:
        return self.error is None and self.plan.blocked is None and not self.failed


# ---------------------------------------------------------------- 네이버 읽기


@dataclass
class NaverView:
    calendar: CalendarInfo
    etags: dict[str, str]  # 지금 있는 모든 일정의 {경로: ETag}
    texts: dict[str, str]  # 이번에 내려받은 원문
    delta: SideDelta


def select_calendars(naver: Naver, settings: SyncSettings) -> list[CalendarInfo]:
    """동기화 대상인 네이버 캘린더들(일정 캘린더만, NAVER_CALENDARS 로 고른 것만)."""
    available = [c for c in naver.calendars() if c.holds_events]
    if not settings.calendars:
        return available
    chosen: list[CalendarInfo] = []
    for name in settings.calendars:
        match = find_calendar(available, name, by_number=False)
        if match is None:
            names = ", ".join(c.name for c in available) or "(없음)"
            raise SyncError(
                "NAVER_CALENDARS 에 적은 캘린더 가운데 네이버에서 찾을 수 없는 이름이 있습니다.",
                f"찾지 못한 이름: {name}\n지금 보이는 캘린더: {names}",
            )
        if match not in chosen:
            chosen.append(match)
    return chosen


def _naver_item(href: str, etag: str, text: str | None, default_tz: str) -> SideItem:
    if text is None:
        return SideItem(key=href, uid=href, etag=etag, error="네이버에서 일정을 내려받지 못했습니다")
    try:
        parsed = parse_ics(text, default_tz)
    except ConversionError as exc:
        return SideItem(key=href, uid=uid_of(text) or href, etag=etag, error=str(exc))
    except Exception as exc:  # noqa: BLE001 - 한 건의 오류로 전체가 멈추지 않게
        message = f"예상하지 못한 변환 오류({type(exc).__name__})"
        return SideItem(key=href, uid=uid_of(text) or href, etag=etag, error=message)
    return SideItem(
        key=href, uid=parsed.uid, etag=etag, event=parsed.event, modified=parsed.last_modified
    )


def observe_naver(
    naver: Naver, pairs: list[Pair], calendar: CalendarInfo, default_tz: str
) -> NaverView:
    """네이버 캘린더 하나의 현재 모습을 읽고, 지난 기록과 달라진 부분을 찾습니다.

    매번 전체 목록(경로+ETag)을 받아 비교합니다. 목록은 가볍고(수십 ms), '목록에 없으면
    삭제된 것'이라고 확실히 말할 수 있어 가장 안전합니다. 본문은 ETag 가 달라진 일정만
    내려받습니다. `pairs` 는 이 캘린더에 속한 짝만 넘겨야 합니다.
    """
    known = {p.naver_href: p for p in pairs}
    etags = naver.list_etags(calendar.href)
    changed = [h for h, e in etags.items() if h not in known or known[h].naver_etag != e]
    texts = naver.fetch(calendar.href, changed) if changed else {}
    upserts = {h: _naver_item(h, etags[h], texts.get(h), default_tz) for h in changed}
    deleted = frozenset(p.naver_href for p in pairs if p.naver_href not in etags)
    return NaverView(
        calendar=calendar,
        etags=etags,
        texts=texts,
        delta=SideDelta(upserts=upserts, deleted=deleted),
    )


# ---------------------------------------------------------------- 구글 읽기


class GoogleView:
    """구글 캘린더의 현재 모습(필요할 때 한 번에 전체를 읽어 둡니다)."""

    def __init__(self, google: GoogleCalendar, default_tz: str) -> None:
        self.google = google
        self.default_tz = default_tz
        self.loaded = False
        self.token: str | None = None
        self.masters: dict[str, dict] = {}  # 일정 ID → 일정(반복 일정이면 원본)
        self.exceptions: dict[str, list[dict]] = {}  # 원본 ID → 따로 고치거나 지운 회차들

    def load(self) -> None:
        items, token = self.google.list_events()
        masters: dict[str, dict] = {}
        exceptions: dict[str, list[dict]] = {}
        for item in items:
            parent = item.get("recurringEventId")
            if parent:
                exceptions.setdefault(parent, []).append(item)
            elif item.get("status") != "cancelled" and item.get("id"):
                masters[item["id"]] = item
        self.masters, self.exceptions, self.token = masters, exceptions, token
        self.loaded = True

    def ensure_loaded(self) -> None:
        if not self.loaded:
            self.load()

    def etag(self, event_id: str) -> str:
        """일정의 버전 표시. 회차 수정이 있으면 그것들까지 합쳐 하나로 만듭니다."""
        master = self.masters[event_id]
        extras = self.exceptions.get(event_id) or []
        if not extras:
            return str(master.get("etag", ""))
        parts = [str(master.get("etag", ""))]
        parts += sorted(f"{e.get('id')}={e.get('etag')}" for e in extras)
        return "x" + hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()

    def side_item(self, event_id: str) -> SideItem:
        master = self.masters[event_id]
        extras = self.exceptions.get(event_id) or []
        uid = uid_for_google_item(master)
        etag = self.etag(event_id)
        stamps = [s for s in (google_modified(i) for i in (master, *extras)) if s is not None]
        try:
            event = google_to_event(master, extras, default_tz=self.default_tz)
        except ConversionError as exc:
            return SideItem(key=event_id, uid=uid, etag=etag, error=str(exc))
        except Exception as exc:  # noqa: BLE001 - 한 건의 오류로 전체가 멈추지 않게
            message = f"예상하지 못한 변환 오류({type(exc).__name__})"
            return SideItem(key=event_id, uid=uid, etag=etag, error=message)
        return SideItem(
            key=event_id, uid=uid, etag=etag, event=event, modified=max(stamps) if stamps else None
        )


def observe_google(
    view: GoogleView, state: State, pairs: list[Pair], ignore_ids: set[str]
) -> tuple[SideDelta, bool]:
    """구글의 변화를 찾습니다. 돌려주는 값은 (변화, 빠른 확인으로 끝났는지).

    지난 실행이 깔끔하게 끝났다면 먼저 '그 뒤로 바뀐 것만'(sync token) 물어봅니다.
    아무것도 없으면 거기서 끝이고, 하나라도 있으면 전체를 읽어 지난 기록과 비교합니다.
    """
    if state.google_sync_token and not state.google_dirty:
        try:
            changed, token = view.google.list_events(state.google_sync_token)
        except SyncTokenExpired:
            changed, token = None, None
        if changed is not None and not changed:
            # 바뀐 것이 없으면 토큰도 그대로 둡니다. 구글은 매번 새 토큰을 주지만, 그걸
            # 저장하면 아무 일도 없었는데 기록 파일이 매번 달라지기 때문입니다.
            view.token = state.google_sync_token
            return SideDelta(), True

    view.load()
    known = {p.google_id: p for p in pairs}
    upserts: dict[str, SideItem] = {}
    for event_id in view.masters:
        if event_id in ignore_ids:
            continue
        pair = known.get(event_id)
        if pair is not None and pair.google_etag == view.etag(event_id):
            continue
        upserts[event_id] = view.side_item(event_id)
    deleted = frozenset(p.google_id for p in pairs if p.google_id not in view.masters)
    return SideDelta(upserts=upserts, deleted=deleted), False


def google_consistent(view: GoogleView, pairs: list[Pair], ignore_ids: set[str]) -> bool:
    """기록이 구글의 현재 모습과 빠짐없이 맞는지. 맞으면 다음엔 빠른 확인만 해도 됩니다."""
    known = {p.google_id: p for p in pairs}
    for event_id in view.masters:
        if event_id in ignore_ids:
            continue
        pair = known.get(event_id)
        if pair is None or pair.google_etag != view.etag(event_id):
            return False
    return all(event_id in view.masters for event_id in known)


# ---------------------------------------------------------------- 실행


def event_label(event: Event | None) -> str:
    """사람이 알아볼 수 있는 한 줄 표시: 날짜와 제목."""
    if event is None:
        return "(내용을 확인할 수 없음)"
    start = event.core.start
    when = start.strftime("%Y-%m-%d") if event.core.all_day else start.strftime("%Y-%m-%d %H:%M")
    repeat = " (반복)" if event.is_recurring else ""
    return f"{when} {event.core.summary or '(제목 없음)'}{repeat}"


class Engine:
    """네이버 캘린더 하나와 구글 캘린더 하나를 서로 맞춥니다."""

    def __init__(
        self,
        naver: Naver,
        google: GoogleCalendar,
        store: SectionStore,
        calendar: CalendarInfo,
        settings: SyncSettings,
        *,
        say: Callable[[str], None] = print,
        details: bool = False,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.naver, self.google, self.store, self.settings = naver, google, store, settings
        self.calendar = calendar
        # 쓰기 권한이 없는 네이버 캘린더(예: 네이버 예약)는 설정과 관계없이 한 방향입니다.
        self.direction = "naver_to_google" if calendar.can_write is False else settings.direction
        self.say, self.details, self.now = say, details, now
        self.nview: NaverView | None = None
        self.gview = GoogleView(google, settings.timezone)
        # 이번 실행에서 구글에 쓴 일정: ID → 쓰기 응답의 ETag(회차 수정이 얽혀 있으면 None)
        self._google_written: dict[str, str | None] = {}
        self._google_touched = False
        self._google_unsettled = False

    # 전체 흐름 -------------------------------------------------------

    def run(self, *, dry_run: bool = False, allow_deletes: bool = False) -> Outcome:
        say, settings = self.say, self.settings
        state = self.store.load()
        state.google_calendar_id = self.google.calendar_id

        say("[1/4] 네이버 캘린더 읽기")
        home = decoded_path(self.calendar.href)
        everything = list(state.pairs.values())
        pairs = [p for p in everything if collection_of(p.naver_href) == home]
        # 이 구글 캘린더에 들어 있지만 다른 네이버 캘린더에서 온 일정(캘린더 연결을 바꾼 경우)
        outside = [p for p in everything if collection_of(p.naver_href) != home]
        ignore_ids = {p.google_id for p in outside}
        nview = self.nview = observe_naver(self.naver, pairs, self.calendar, settings.timezone)
        say(
            f"      일정 {len(nview.etags)}건, 새로 읽은 일정 {len(nview.delta.upserts)}건, "
            f"사라진 일정 {len(nview.delta.deleted)}건"
        )

        say("[2/4] 구글 캘린더 읽기")
        gdelta, quick = observe_google(self.gview, state, pairs, ignore_ids)
        if quick:
            say("      지난 실행 이후 바뀐 것이 없습니다(빠른 확인)")
        else:
            say(
                f"      일정 {len(self.gview.masters)}건, 새로 읽은 일정 {len(gdelta.upserts)}건, "
                f"사라진 일정 {len(gdelta.deleted)}건"
            )

        policy = Policy(
            conflict=settings.conflict,
            direction=self.direction,
            max_deletes=_NO_LIMIT if allow_deletes else settings.max_deletes,
            max_delete_ratio=1.0 if allow_deletes else 0.5,
        )
        plan = make_plan(pairs, nview.delta, gdelta, policy, evict=outside)
        outcome = Outcome(plan=plan, dry_run=dry_run)
        if outside:
            outcome.warnings.append(
                f"다른 네이버 캘린더에서 온 일정 {len(outside)}건이 이 구글 캘린더에 섞여 있어, "
                "구글 쪽 사본을 지웁니다(네이버 원본은 그대로 둡니다)."
            )

        if self.direction == "both":
            direction = "양방향"
        elif self.calendar.can_write is False:
            direction = "네이버 → 구글 한 방향, 읽기 전용 캘린더"
        else:
            direction = "네이버 → 구글 한 방향"
        say(f"[3/4] 계획 ({direction})")
        self._describe(plan)
        for warning in outcome.warnings:
            say(f"      참고: {warning}")
        already_shown = len(outcome.warnings)

        if dry_run:
            return outcome
        if plan.blocked:
            say(f"\n중단: {plan.blocked}")
            return outcome

        say("[4/4] 반영")
        table = dict(state.pairs)
        for pair in plan.state_put:
            table[pair.uid] = pair
        for uid in plan.state_drop:
            table.pop(uid, None)
        self._execute(plan, table, outcome)
        self._settle_google(table, outcome)

        for conflict in plan.conflicts:
            if any(a.uid == conflict.uid for a in outcome.done):
                state.note_conflict(self._conflict_note(conflict))
        state.pairs = table
        state.google_sync_token = self.gview.token or ""
        if self._google_unsettled:
            state.google_dirty = True
        elif self.gview.loaded:
            in_scope = [p for p in table.values() if collection_of(p.naver_href) == home]
            state.google_dirty = not google_consistent(self.gview, in_scope, ignore_ids)
        else:
            state.google_dirty = False  # 빠른 확인으로 끝났고 구글에 쓴 것도 없음
        self.store.save(state)
        self._summarize(outcome, already_shown)
        return outcome

    # 계획 출력 -------------------------------------------------------

    def _describe(self, plan: Plan) -> None:
        say = self.say
        counts = plan.counts()
        for side in (Side.GOOGLE, Side.NAVER):
            say(
                f"      {side.label}에 "
                + ", ".join(
                    f"{_OP_LABEL[op]} {counts.get(f'{side.value}.{op.value}', 0)}건"
                    for op in (Op.CREATE, Op.UPDATE, Op.DELETE)
                )
            )
        if plan.state_put or plan.state_drop:
            say(
                f"      기록만 갱신 {len(plan.state_put) + len(plan.state_drop)}건"
                "(양쪽이 이미 같아 캘린더는 건드리지 않음)"
            )
        if plan.conflicts:
            say(f"      충돌 {len(plan.conflicts)}건: 양쪽에서 다르게 고쳐져 규칙대로 한쪽으로 맞춥니다")
        if plan.suppressed:
            say(
                f"      보류 {len(plan.suppressed)}건: 구글 쪽 변경이지만 네이버를 고칠 수 없는 "
                "설정(한 방향 모드·읽기 전용 캘린더)이라 넘기지 않습니다"
            )
        skipped: dict[tuple[str, str], int] = {}
        for problem in plan.problems:
            key = (problem.side.label, problem.message)
            skipped[key] = skipped.get(key, 0) + 1
        for (label, message), count in skipped.items():
            say(f"      건너뜀 {count}건({label}): {message}")
        if plan.blocked:
            say(f"      ※ {plan.blocked}")
        if not self.details:
            return
        for action in plan.actions:
            say(f"        {self._action_line(action)}")
        for conflict in plan.conflicts:
            say(f"        충돌에서 밀려나는 내용: {event_label(conflict.lost)}  ({conflict.reason})")
        for action in plan.suppressed:
            say(f"        보류: {self._action_line(action)}")

    def _action_line(self, action: Action) -> str:
        event = action.event if action.event is not None else self._peek(action)
        return (
            f"{action.target.label} {_OP_LABEL[action.op]}: {event_label(event)}  ← {action.reason}"
        )

    def _peek(self, action: Action) -> Event | None:
        """지워질 일정의 현재 내용(화면 표시용)."""
        try:
            if action.target is Side.GOOGLE:
                self.gview.ensure_loaded()
                if action.target_key in self.gview.masters:
                    return self.gview.side_item(action.target_key).event
                return None
            text = self.naver.get(action.target_key) if action.target_key else None
            return parse_ics(text, self.settings.timezone).event if text else None
        except Exception:  # noqa: BLE001 - 표시용이라 실패해도 진행
            return None

    # 반영 ------------------------------------------------------------

    def _execute(self, plan: Plan, table: dict[str, Pair], outcome: Outcome) -> None:
        # 추가·수정을 먼저 하고 삭제는 마지막에 합니다.
        for action in sorted(plan.actions, key=lambda a: a.op is Op.DELETE):
            uid = action.pair.uid if action.pair else action.uid
            try:
                result = self._apply(action, uid, outcome)
            except (NaverError, GoogleError) as exc:
                outcome.failed.append((action, str(exc)))
                continue
            except httpx.HTTPError as exc:
                outcome.failed.append((action, f"네트워크 오류({type(exc).__name__})"))
                continue
            outcome.done.append(action)
            if result is None:
                table.pop(uid, None)
            else:
                table[uid] = result

    def _apply(self, action: Action, uid: str, outcome: Outcome) -> Pair | None:
        if action.target is Side.GOOGLE:
            if action.op is Op.DELETE:
                self._google_delete(action)
                return None
            event_id, etag = self._google_write(action, uid, outcome)
            source = action.source  # 내용의 출처인 네이버 일정
            return Pair(uid, source.key, source.etag, event_id, etag, content_hash(action.event))
        if action.op is Op.DELETE:
            self.naver.delete(action.target_key, action.target_etag)
            return None
        href, etag = self._naver_write(action, uid)
        source = action.source  # 내용의 출처인 구글 일정
        return Pair(uid, href, etag, source.key, source.etag, content_hash(action.event))

    # 구글에 쓰기

    def _google_write(self, action: Action, uid: str, outcome: Outcome) -> tuple[str, str]:
        event, google = action.event, self.google
        existing: list[dict] = []
        if action.op is Op.CREATE:
            event_id = action.pair.google_id if action.pair else google_id_for_uid(uid)
            body = event_to_google(event, naver_uid=uid if needs_link(uid, event_id) else None)
            try:
                item = google.insert_event({**without_nulls(body), "id": event_id})
            except AlreadyExists:
                # 예전에 지운 같은 ID 의 일정이 구글에 남아 있는 경우: 되살려서 덮어씁니다.
                current = google.get_event(event_id)
                if current is not None and current.get("status") != "cancelled":
                    raise GoogleStale("같은 ID 의 일정이 구글에 이미 있어 덮어쓰지 않았습니다.") from None
                item = google.patch_event(event_id, {**body, "status": "confirmed"})
        else:
            event_id = action.target_key
            self.gview.ensure_loaded()
            master = self.gview.masters.get(event_id)
            if master is None:
                raise GoogleStale("구글에서 그 일정이 사라져 수정하지 않았습니다.")
            if action.target_etag and self.gview.etag(event_id) != action.target_etag:
                raise GoogleStale("그 사이 구글에서 일정이 또 바뀌어 덮어쓰지 않았습니다.")
            body = event_to_google(event, naver_uid=uid if needs_link(uid, event_id) else None)
            item = google.patch_event(event_id, body, etag=master.get("etag"))
            existing = self.gview.exceptions.get(event_id) or []
        self._google_touched = True

        simple = not (existing or event.overrides)
        if not simple:
            try:
                self._sync_exceptions(event_id, event, existing)
            except (GoogleError, ConversionError) as exc:
                # 본체는 이미 썼으므로 실패로 되돌리지 않습니다. 다음에 네이버 쪽이 다시
                # 바뀌면 그때 한 번 더 맞춰집니다.
                outcome.warnings.append(f"구글의 개별 회차 수정을 다 반영하지 못했습니다: {exc}")
        self._google_written[event_id] = item.get("etag") if simple else None
        return event_id, str(item.get("etag", ""))

    def _sync_exceptions(self, event_id: str, event: Event, existing: list[dict]) -> None:
        """반복 일정에서 '한 회차만 고친 내용'을 구글에 맞춰 넣습니다."""
        core, google, tz = event.core, self.google, self.settings.timezone
        desired = {
            when_key(override.original_start): (override, body)
            for override, (_, body) in zip(event.overrides, override_bodies(event))
        }
        excluded = {when_key(w) for w in event.exdates}
        current = {when_key(exception_start(item, core, tz)): item for item in existing}

        for key, item in current.items():
            if key in desired:
                continue
            if key in excluded:  # 그 회차는 빠져야 함
                if item.get("status") != "cancelled":
                    google.delete_event(item["id"])
            else:  # 회차 수정이 없어졌으므로 원래 모습으로 되돌림
                original = exception_start(item, core, tz)
                google.patch_event(item["id"], {**occurrence_body(core, original), "status": "confirmed"})
        for key, (override, body) in desired.items():
            item = current.get(key)
            if item is None:
                found = google.instance_at(event_id, override.original_start.isoformat())
                target = found["id"] if found else instance_id(event_id, override.original_start)
            else:
                target = item["id"]
            google.patch_event(target, {**body, "status": "confirmed"})

    def _google_delete(self, action: Action) -> None:
        event_id = action.target_key
        self.gview.ensure_loaded()
        master = self.gview.masters.get(event_id)
        if master is None:
            return  # 이미 없음
        if action.target_etag and self.gview.etag(event_id) != action.target_etag:
            raise GoogleStale("그 사이 구글에서 일정이 바뀌어 지우지 않았습니다.")
        self.google.delete_event(event_id, etag=master.get("etag"))
        self._google_touched = True

    def _settle_google(self, table: dict[str, Pair], outcome: Outcome) -> None:
        """구글에 쓴 뒤 전체를 한 번 더 읽어, 기록을 서버의 실제 버전에 맞춥니다."""
        if not self._google_touched:
            return
        try:
            self.gview.load()
        except (GoogleError, httpx.HTTPError):
            self._google_unsettled = True  # 확인하지 못했으니 다음 실행에서 전체를 다시 봅니다
            self.gview.token = None
            return
        by_id = {pair.google_id: pair for pair in table.values()}
        differing = 0
        for event_id, written_etag in self._google_written.items():
            pair = by_id.get(event_id)
            if pair is None or event_id not in self.gview.masters:
                continue
            actual = self.gview.etag(event_id)
            if written_etag is not None and actual != written_etag:
                continue  # 우리가 쓴 직후 누군가 또 고침: 다음 실행이 알아채도록 그대로 둡니다
            stored = self.gview.side_item(event_id)
            if stored.event is None or content_hash(stored.event) != pair.synced_hash:
                differing += 1
            table[pair.uid] = replace(pair, google_etag=actual)
        if differing:
            outcome.warnings.append(
                f"구글에 저장된 내용이 보낸 내용과 조금 다른 일정이 {differing}건 있습니다"
                "(구글이 일부 항목을 바꿔 저장함). 일정 자체는 동기화됐습니다."
            )

    # 네이버에 쓰기

    def _naver_write(self, action: Action, uid: str) -> tuple[str, str]:
        event = action.event
        google_id = action.source.key if action.source else None
        if action.op is Op.CREATE:
            ics = build_ics(event, uid, google_id=google_id, now=self.now())
            return self.naver.create(self.calendar.href, uid, ics)
        href, etag = action.target_key, action.target_etag
        base = self.nview.texts.get(href) or self.naver.get(href)
        if base is None:
            raise Stale("네이버에서 그 일정이 사라져 수정하지 않았습니다.")
        # 기존 일정의 UID 는 절대 바꾸지 않습니다(바꾸면 네이버에 일정이 하나 더 생깁니다).
        ics = build_ics(event, uid_of(base) or uid, base_ics=base, google_id=google_id, now=self.now())
        return href, self.naver.update(href, ics, etag)

    # 마무리 ----------------------------------------------------------

    def _conflict_note(self, conflict) -> dict:
        core = conflict.lost.core
        return {
            "at": self.now().isoformat(timespec="seconds"),
            "uid": conflict.uid,
            "kept": conflict.winner.value,
            "reason": conflict.reason,
            "lost": {
                "summary": core.summary,
                "start": core.start.isoformat(),
                "end": core.end.isoformat(),
                "location": core.location,
                "description": core.description,
            },
        }

    def _summarize(self, outcome: Outcome, already_shown: int) -> None:
        say = self.say
        counts: dict[str, int] = {}
        for action in outcome.done:
            key = f"{action.target.label} {_OP_LABEL[action.op]}"
            counts[key] = counts.get(key, 0) + 1
        done = ", ".join(f"{k} {v}건" for k, v in counts.items()) or "바꾼 것 없음"
        say(f"      완료: {done}")
        for action, message in outcome.failed:
            label = f" [{event_label(action.event)}]" if self.details and action.event else ""
            say(f"      실패: {action.target.label} {_OP_LABEL[action.op]}{label} - {message}")
        for warning in outcome.warnings[already_shown:]:
            say(f"      참고: {warning}")
        if outcome.failed:
            say("      실패한 건은 다음 실행에서 다시 시도합니다.")


# ---------------------------------------------------------------- 캘린더 여러 쌍


def google_calendar_name(naver_name: str) -> str:
    """네이버 캘린더의 짝이 될 구글 캘린더를 새로 만들 때 붙이는 이름.

    네이버에서 쓰는 이름을 그대로 씁니다. 다만 '내 캘린더'는 구글 화면의 목록 제목과 똑같아
    헷갈리므로 앞에 '네이버'를 붙입니다. 만든 뒤에는 구글에서 자유롭게 바꿔도 됩니다.
    """
    name = naver_name.strip()
    return f"네이버 {name}" if name in _AMBIGUOUS_NAMES else name


def sync_all(
    naver: Naver,
    open_google: Callable[[str], GoogleCalendar],
    store: FileStateStore,
    settings: SyncSettings,
    mapping: dict[str, str],
    *,
    say: Callable[[str], None] = print,
    details: bool = False,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    dry_run: bool = False,
    allow_deletes: bool = False,
) -> list[Outcome]:
    """연결된 캘린더 쌍을 하나씩 동기화합니다.

    `mapping` 은 {네이버 캘린더 ID: 구글 캘린더 ID}, `open_google` 은 구글 캘린더 ID 를
    받아 그 캘린더용 접속 객체를 만들어 주는 함수입니다.
    """
    calendars = select_calendars(naver, settings)
    linked = [
        (calendar, mapping[naver_calendar_id(calendar.href)])
        for calendar in calendars
        if naver_calendar_id(calendar.href) in mapping
    ]
    if not linked:
        raise SyncError(
            "구글 캘린더와 연결된 네이버 캘린더가 없습니다. 먼저 `uv run calsync auth` 를 실행하세요."
        )
    outcomes: list[Outcome] = []
    for index, (calendar, google_id) in enumerate(linked, 1):
        say(f"■ 캘린더 {index}/{len(linked)}" + (f": {calendar.name}" if details else ""))
        try:
            with open_google(google_id) as google:
                engine = Engine(
                    naver,
                    google,
                    store.section(google_id),
                    calendar,
                    settings,
                    say=say,
                    details=details,
                    now=now,
                )
                outcome = engine.run(dry_run=dry_run, allow_deletes=allow_deletes)
        except (NaverError, GoogleError) as exc:
            # 한 캘린더가 막혀도 나머지 캘린더는 계속합니다.
            say(f"      이 캘린더는 진행하지 못했습니다: {exc}")
            outcome = Outcome(plan=Plan(), dry_run=dry_run, error=str(exc))
        outcomes.append(outcome)
        say("")
    unlinked = len(calendars) - len(linked)
    if unlinked:
        say(
            f"참고: 구글 쪽 짝이 아직 없는 네이버 캘린더 {unlinked}개는 건너뛰었습니다. "
            "`uv run calsync auth` 를 실행하면 짝이 만들어집니다."
        )
    if dry_run:
        say("dry-run 이라 여기까지만 합니다. 캘린더와 기록은 아무것도 바뀌지 않았습니다.")
    return outcomes
