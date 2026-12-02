"""동기화 계획 세우기: 무엇을 어느 쪽에 추가/수정/삭제할지 결정합니다.

이 파일은 네트워크를 전혀 쓰지 않습니다. "지난번 동기화 상태 + 이번에 양쪽에서
관찰한 변화"를 받아 작업 목록(Plan)만 만듭니다. 실제 반영은 실행기가 하고,
dry-run 은 이 Plan 을 출력만 합니다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Iterable, Mapping

from .ids import collection_of, needs_link
from .model import Event, content_hash


class Side(str, Enum):
    NAVER = "naver"
    GOOGLE = "google"

    @property
    def other(self) -> "Side":
        return Side.GOOGLE if self is Side.NAVER else Side.NAVER

    @property
    def label(self) -> str:
        return "네이버" if self is Side.NAVER else "구글"


class Op(str, Enum):
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


@dataclass(frozen=True)
class SideItem:
    """한쪽 캘린더에서 이번에 관찰한 일정 한 건."""

    key: str  # 네이버: 리소스 경로(href) / 구글: 이벤트 ID
    uid: str  # 짝을 찾는 기준(ids.py 참고)
    etag: str  # 서버가 주는 버전 표시. 내용이 바뀌면 달라집니다
    event: Event | None = None
    modified: datetime | None = None  # 최종 수정 시각(UTC)
    error: str | None = None  # 변환 실패 사유. 있으면 event 는 None


@dataclass(frozen=True)
class SideDelta:
    """한쪽 캘린더의 변화: 새로 생겼거나 바뀌었을 수 있는 항목과 삭제된 항목."""

    upserts: Mapping[str, SideItem] = field(default_factory=dict)  # key → 항목
    deleted: frozenset[str] = frozenset()  # 삭제된 항목의 key


@dataclass(frozen=True)
class Pair:
    """상태 파일에 저장하는 한 줄: 네이버 일정과 구글 일정의 짝."""

    uid: str
    naver_href: str
    naver_etag: str
    google_id: str
    google_etag: str
    synced_hash: str  # 마지막으로 양쪽이 일치했을 때의 내용 지문


@dataclass(frozen=True)
class Policy:
    conflict: str = "latest"  # latest(나중에 수정한 쪽) | naver | google
    tiebreak: Side = Side.NAVER  # 수정 시각을 알 수 없거나 같을 때 남길 쪽
    direction: str = "both"  # both | naver_to_google
    max_deletes: int = 10  # 한 번에 이보다 많이 지우려 하면 중단
    # 짝이 4건 넘게, 그리고 전체의 이 비율 넘게 한꺼번에 지워지려 하면 중단
    max_delete_ratio: float = 0.5
    # 쓰기 권한이 없는 네이버 캘린더들의 경로(ids.collection_of 형식). 여기 속한 일정은
    # 네이버 → 구글 한 방향으로만 다룹니다.
    readonly_naver: frozenset[str] = frozenset()

    def one_way(self, naver_href: str | None) -> bool:
        """이 네이버 일정에 대해서는 네이버 쪽을 고칠 수 없는가."""
        if self.direction == "naver_to_google":
            return True
        return bool(naver_href) and collection_of(naver_href) in self.readonly_naver


@dataclass(frozen=True)
class Action:
    """원격 캘린더에 실제로 써야 하는 작업 한 건."""

    op: Op
    target: Side  # 쓰는 쪽
    uid: str
    reason: str
    event: Event | None = None  # 쓸 내용(삭제면 None)
    source: SideItem | None = None  # 내용의 출처가 된 항목
    pair: Pair | None = None  # 기존 짝(없던 일정이면 None)
    target_key: str | None = None  # 수정/삭제할 대상의 key
    target_etag: str | None = None  # 그 사이 또 바뀌지 않았는지 확인할 etag


@dataclass(frozen=True)
class Conflict:
    uid: str
    winner: Side
    lost: Event  # 밀려난 쪽의 내용(복구용 기록)
    reason: str


@dataclass(frozen=True)
class Problem:
    side: Side
    key: str
    uid: str
    message: str


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)
    state_put: list[Pair] = field(default_factory=list)  # 원격 변경 없이 상태만 갱신
    state_drop: list[str] = field(default_factory=list)  # 상태에서 지울 uid
    conflicts: list[Conflict] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)  # 건너뛴 일정
    suppressed: list[Action] = field(default_factory=list)  # 단방향 모드라 보류한 작업
    blocked: str | None = None  # 값이 있으면 실행하지 않고 중단

    def counts(self) -> dict[str, int]:
        """'네이버 추가 2건' 같은 요약용 집계."""
        result: dict[str, int] = {}
        for action in self.actions:
            key = f"{action.target.value}.{action.op.value}"
            result[key] = result.get(key, 0) + 1
        return result

    @property
    def is_empty(self) -> bool:
        return not (self.actions or self.state_put or self.state_drop)


class _Status(Enum):
    UNCHANGED = "unchanged"
    TOUCHED = "touched"  # etag 만 바뀌고 내용은 그대로
    MODIFIED = "modified"
    DELETED = "deleted"
    BROKEN = "broken"  # 바뀌었는데 변환에 실패


def _observe(
    delta: SideDelta, key: str, etag: str, synced_hash: str
) -> tuple[_Status, SideItem | None]:
    if key in delta.deleted:
        return _Status.DELETED, None
    item = delta.upserts.get(key)
    if item is None or item.etag == etag:
        return _Status.UNCHANGED, None
    if item.error or item.event is None:
        return _Status.BROKEN, item
    if content_hash(item.event) == synced_hash:
        return _Status.TOUCHED, item
    return _Status.MODIFIED, item


def _winner(naver: SideItem, google: SideItem, policy: Policy) -> tuple[Side, str]:
    if policy.direction == "naver_to_google":
        return Side.NAVER, "단방향 모드(네이버 → 구글)"
    if policy.one_way(naver.key):
        return Side.NAVER, "네이버 쪽이 읽기 전용 캘린더"
    if policy.conflict in (Side.NAVER.value, Side.GOOGLE.value):
        side = Side(policy.conflict)
        return side, f"설정에 따라 항상 {side.label} 우선"
    if naver.modified and google.modified and naver.modified != google.modified:
        side = Side.NAVER if naver.modified > google.modified else Side.GOOGLE
        return side, f"{side.label} 쪽을 더 나중에 수정"
    return policy.tiebreak, f"수정 시각을 비교할 수 없어 {policy.tiebreak.label} 우선"


def _origin(uid: str, google_id: str) -> Side | None:
    """UID 와 구글 ID 의 모양으로 그 일정이 처음 만들어진 쪽을 알아냅니다."""
    if uid == f"{google_id}@google.com":
        return Side.GOOGLE
    if needs_link(uid, google_id):
        return Side.NAVER
    return None


class _Planner:
    def __init__(self, policy: Policy) -> None:
        self.policy = policy
        self.plan = Plan()

    # 작업 등록 -------------------------------------------------------

    def _emit(self, action: Action) -> None:
        if action.target is Side.NAVER:
            # 고치거나 지울 네이버 일정의 위치(새로 만드는 경우는 None)
            where = action.target_key or (action.pair.naver_href if action.pair else None)
            if self.policy.one_way(where):
                self.plan.suppressed.append(action)
                return
        self.plan.actions.append(action)

    def _problem(self, side: Side, item: SideItem, message: str | None = None) -> None:
        self.plan.problems.append(
            Problem(side, item.key, item.uid, message or item.error or "변환 실패")
        )

    def _write(
        self,
        op: Op,
        target: Side,
        source: SideItem,
        reason: str,
        pair: Pair | None,
        target_item: SideItem | None = None,
    ) -> None:
        """source 의 내용을 target 쪽에 쓰는 작업."""
        key = etag = None
        if op is Op.UPDATE and pair is not None:
            key = pair.naver_href if target is Side.NAVER else pair.google_id
            etag = pair.naver_etag if target is Side.NAVER else pair.google_etag
        if target_item is not None:  # 대상 쪽도 이번에 관찰했으면 그 최신 값 사용
            key, etag = target_item.key, target_item.etag
        self._emit(
            Action(
                op=op,
                target=target,
                uid=source.uid,
                reason=reason,
                event=source.event,
                source=source,
                pair=pair,
                target_key=key,
                target_etag=etag,
            )
        )

    def _delete(self, target: Side, pair: Pair, item: SideItem | None, reason: str) -> None:
        key = pair.naver_href if target is Side.NAVER else pair.google_id
        etag = pair.naver_etag if target is Side.NAVER else pair.google_etag
        if item is not None:
            key, etag = item.key, item.etag
        self._emit(
            Action(
                op=Op.DELETE,
                target=target,
                uid=pair.uid,
                reason=reason,
                pair=pair,
                target_key=key,
                target_etag=etag,
            )
        )

    def _resolve_conflict(
        self, naver: SideItem, google: SideItem, pair: Pair | None
    ) -> None:
        winner, why = _winner(naver, google, self.policy)
        if pair is None and not self.policy.one_way(naver.key):
            # 지난 기록이 없으면(상태 파일 분실 등) 어느 쪽이 '나중에 고친 것'인지 믿을 수
            # 없습니다. 그 일정이 처음 만들어진 쪽을 원본으로 봅니다.
            origin = _origin(naver.uid, google.key)
            if origin is not None:
                winner, why = origin, f"지난 기록이 없어 처음 만들어진 쪽({origin.label}) 우선"
        won, lost = (naver, google) if winner is Side.NAVER else (google, naver)
        self.plan.conflicts.append(Conflict(naver.uid, winner, lost.event, why))
        self._write(Op.UPDATE, winner.other, won, f"충돌: {why}", pair, target_item=lost)

    # 판단 ------------------------------------------------------------

    def existing(
        self,
        pair: Pair,
        n_status: _Status,
        n_item: SideItem | None,
        g_status: _Status,
        g_item: SideItem | None,
    ) -> None:
        """지난번에 짝이었던 일정 한 쌍을 판단합니다."""
        S = _Status
        if n_status is S.BROKEN or g_status is S.BROKEN:
            # 변환에 실패한 일정은 건드리지 않고 다음 실행에서 다시 시도합니다.
            if n_status is S.BROKEN:
                self._problem(Side.NAVER, n_item)
            if g_status is S.BROKEN:
                self._problem(Side.GOOGLE, g_item)
            return

        quiet = (S.UNCHANGED, S.TOUCHED)
        if n_status in quiet and g_status in quiet:
            if n_item is not None or g_item is not None:  # etag 또는 경로만 바뀜
                self.plan.state_put.append(self._refreshed(pair, n_item, g_item, pair.synced_hash))
            return

        if n_status is S.DELETED and g_status is S.DELETED:
            self.plan.state_drop.append(pair.uid)
        elif n_status is S.MODIFIED and g_status is S.MODIFIED:
            if content_hash(n_item.event) == content_hash(g_item.event):
                # 양쪽을 똑같이 고친 경우: 쓸 것은 없고 상태만 맞춥니다.
                self.plan.state_put.append(
                    self._refreshed(pair, n_item, g_item, content_hash(n_item.event))
                )
            else:
                self._resolve_conflict(n_item, g_item, pair)
        elif n_status is S.MODIFIED and g_status is S.DELETED:
            self._write(Op.CREATE, Side.GOOGLE, n_item, "구글에서 지웠지만 네이버에서 수정됨(수정 우선)", pair)
        elif n_status is S.DELETED and g_status is S.MODIFIED:
            if self.policy.one_way(pair.naver_href):
                self._delete(Side.GOOGLE, pair, g_item, "네이버에서 삭제됨(네이버 → 구글 한 방향)")
            else:
                self._write(Op.CREATE, Side.NAVER, g_item, "네이버에서 지웠지만 구글에서 수정됨(수정 우선)", pair)
        elif n_status is S.MODIFIED:
            self._write(Op.UPDATE, Side.GOOGLE, n_item, "네이버에서 수정됨", pair, target_item=g_item)
        elif g_status is S.MODIFIED:
            self._write(Op.UPDATE, Side.NAVER, g_item, "구글에서 수정됨", pair, target_item=n_item)
        elif n_status is S.DELETED:
            self._delete(Side.GOOGLE, pair, g_item, "네이버에서 삭제됨")
        elif g_status is S.DELETED:
            self._delete(Side.NAVER, pair, n_item, "구글에서 삭제됨")

    @staticmethod
    def _refreshed(
        pair: Pair, n_item: SideItem | None, g_item: SideItem | None, synced_hash: str
    ) -> Pair:
        return Pair(
            uid=pair.uid,
            naver_href=n_item.key if n_item else pair.naver_href,
            naver_etag=n_item.etag if n_item else pair.naver_etag,
            google_id=g_item.key if g_item else pair.google_id,
            google_etag=g_item.etag if g_item else pair.google_etag,
            synced_hash=synced_hash,
        )

    def unpaired(self, naver: SideItem | None, google: SideItem | None) -> None:
        """상태 파일에 없는 일정: 새로 생겼거나, 이미 양쪽에 있는데 기록만 없는 경우."""
        for side, item in ((Side.NAVER, naver), (Side.GOOGLE, google)):
            if item is not None and (item.error or item.event is None):
                self._problem(side, item)
        if (naver and naver.event is None) or (google and google.event is None):
            return

        if naver and google:
            n_hash, g_hash = content_hash(naver.event), content_hash(google.event)
            if n_hash == g_hash:
                self.plan.state_put.append(self._adopt(naver, google, n_hash))
            else:
                self._resolve_conflict(naver, google, None)
        elif naver:
            self._write(Op.CREATE, Side.GOOGLE, naver, "네이버에 새로 생김", None)
        elif google:
            self._write(Op.CREATE, Side.NAVER, google, "구글에 새로 생김", None)

    @staticmethod
    def _adopt(naver: SideItem, google: SideItem, synced_hash: str) -> Pair:
        return Pair(
            uid=naver.uid,
            naver_href=naver.key,
            naver_etag=naver.etag,
            google_id=google.key,
            google_etag=google.etag,
            synced_hash=synced_hash,
        )


def make_plan(
    pairs: Iterable[Pair],
    naver: SideDelta,
    google: SideDelta,
    policy: Policy = Policy(),
    evict: Iterable[Pair] = (),
) -> Plan:
    """지난 상태와 양쪽의 변화를 비교해 작업 목록을 만듭니다.

    `evict` 는 이 구글 캘린더에 들어 있지만 이제는 짝이 아닌 네이버 캘린더의 일정들입니다
    (캘린더 연결을 바꾼 경우). 구글 쪽 사본만 지우고 네이버는 건드리지 않습니다.
    """
    pairs = list(pairs)
    evict = list(evict)
    planner = _Planner(policy)
    plan = planner.plan
    for stray in evict:
        plan.actions.append(
            Action(
                op=Op.DELETE,
                target=Side.GOOGLE,
                uid=stray.uid,
                reason="이 구글 캘린더와 짝이 아닌 네이버 캘린더의 일정",
                pair=stray,
                target_key=stray.google_id,
            )
        )

    known_naver = {p.naver_href for p in pairs}
    known_google = {p.google_id for p in pairs}
    known_uids = {p.uid for p in pairs}

    # 상태에 없는 key 로 나타난 항목 = 새 일정 후보. UID 가 겹치면 하나만 받습니다.
    def collect_new(side: Side, delta: SideDelta, known: set[str]) -> dict[str, SideItem]:
        fresh: dict[str, SideItem] = {}
        for key in sorted(delta.upserts):
            item = delta.upserts[key]
            if key in known:
                continue
            if item.uid in fresh:
                plan.problems.append(
                    Problem(side, key, item.uid, "같은 UID 의 일정이 여러 개 있어 하나만 동기화합니다")
                )
                continue
            fresh[item.uid] = item
        return fresh

    new_naver = collect_new(Side.NAVER, naver, known_naver)
    new_google = collect_new(Side.GOOGLE, google, known_google)

    # 1) 지난번에 짝이었던 일정들
    for pair in pairs:
        n_status, n_item = _observe(naver, pair.naver_href, pair.naver_etag, pair.synced_hash)
        g_status, g_item = _observe(google, pair.google_id, pair.google_etag, pair.synced_hash)

        # 같은 UID 가 다른 경로/ID 로 다시 나타났으면 삭제가 아니라 '이동'입니다.
        if n_status is _Status.DELETED and pair.uid in new_naver:
            n_item = new_naver.pop(pair.uid)
            n_status = _moved_status(n_item, pair)
        if g_status is _Status.DELETED and pair.uid in new_google:
            g_item = new_google.pop(pair.uid)
            g_status = _moved_status(g_item, pair)

        planner.existing(pair, n_status, n_item, g_status, g_item)

    # 이미 짝이 있는 UID 가 또 나타난 경우(다른 캘린더에 복사본 등)는 건너뜁니다.
    for side, fresh in ((Side.NAVER, new_naver), (Side.GOOGLE, new_google)):
        for uid in [u for u in fresh if u in known_uids]:
            item = fresh.pop(uid)
            plan.problems.append(
                Problem(side, item.key, uid, "이미 동기화 중인 일정과 UID 가 같아 건너뜁니다")
            )

    # 2) 내용이 완전히 같은 일정이 양쪽에 따로 있으면 새로 만들지 않고 짝으로 묶습니다.
    _match_by_content(planner, new_naver, new_google)

    # 3) 나머지: UID 가 같으면 같은 일정, 한쪽에만 있으면 반대쪽에 생성
    for uid in sorted(set(new_naver) | set(new_google)):
        planner.unpaired(new_naver.get(uid), new_google.get(uid))

    deletes = sum(1 for a in plan.actions if a.op is Op.DELETE)
    if deletes > policy.max_deletes:
        plan.blocked = (
            f"삭제 예정이 {deletes}건으로 한도({policy.max_deletes}건)를 넘어 중단합니다. "
            "의도한 삭제라면 --allow-deletes 를 붙여 다시 실행하세요."
        )
    elif deletes > 3 and deletes > (len(pairs) + len(evict)) * policy.max_delete_ratio:
        plan.blocked = (
            f"동기화 중인 일정 {len(pairs) + len(evict)}건 가운데 {deletes}건을 한꺼번에 지우려 해서 중단합니다. "
            "의도한 삭제라면 --allow-deletes 를 붙여 다시 실행하세요."
        )
    return plan


def _moved_status(item: SideItem, pair: Pair) -> _Status:
    if item.error or item.event is None:
        return _Status.BROKEN
    if content_hash(item.event) == pair.synced_hash:
        return _Status.TOUCHED
    return _Status.MODIFIED


def _match_by_content(
    planner: _Planner, new_naver: dict[str, SideItem], new_google: dict[str, SideItem]
) -> None:
    by_hash: dict[str, list[str]] = {}
    for uid in sorted(new_google):
        item = new_google[uid]
        if item.event is not None and uid not in new_naver:
            by_hash.setdefault(content_hash(item.event), []).append(uid)
    for uid in sorted(new_naver):
        item = new_naver[uid]
        if item.event is None or uid in new_google:
            continue
        digest = content_hash(item.event)
        candidates = by_hash.get(digest)
        if not candidates:
            continue
        google_item = new_google.pop(candidates.pop(0))
        del new_naver[uid]
        planner.plan.state_put.append(planner._adopt(item, google_item, digest))
