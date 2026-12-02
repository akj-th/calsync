"""동기화 계획(충돌 해결, 삭제 추적, 중복 방지) 테스트."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from calsync.model import Core, content_hash, make_event
from calsync.planner import Op, Pair, Policy, Side, SideDelta, SideItem, make_plan

SEOUL = ZoneInfo("Asia/Seoul")
T0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)


def ev(title: str = "가족 저녁", hour: int = 18):
    start = datetime(2026, 12, 1, hour, tzinfo=SEOUL)
    return make_event(
        Core(summary=title, start=start, end=start + timedelta(hours=1), tzid="Asia/Seoul")
    )


def naver_item(uid="u1", etag="n2", event=None, minutes=0, key=None, error=None):
    return SideItem(
        key=key or f"/cal/{uid}.ics",
        uid=uid,
        etag=etag,
        event=None if error else (event or ev()),
        modified=T0 + timedelta(minutes=minutes),
        error=error,
    )


def google_item(uid="u1", etag="g2", event=None, minutes=0, key=None, error=None):
    return SideItem(
        key=key or f"gid-{uid}",
        uid=uid,
        etag=etag,
        event=None if error else (event or ev()),
        modified=T0 + timedelta(minutes=minutes),
        error=error,
    )


def pair(uid="u1", event=None) -> Pair:
    return Pair(
        uid=uid,
        naver_href=f"/cal/{uid}.ics",
        naver_etag="n1",
        google_id=f"gid-{uid}",
        google_etag="g1",
        synced_hash=content_hash(event or ev()),
    )


def delta(*items: SideItem, deleted=()) -> SideDelta:
    return SideDelta(upserts={i.key: i for i in items}, deleted=frozenset(deleted))


NOTHING = SideDelta()


def only_action(plan):
    assert len(plan.actions) == 1, plan.actions
    return plan.actions[0]


# ---------------------------------------------------------------- 변화 없음


def test_nothing_changed():
    plan = make_plan([pair()], NOTHING, NOTHING)
    assert plan.is_empty and plan.blocked is None


def test_our_own_write_is_not_seen_as_a_change():
    # 지난번에 우리가 쓴 결과가 '변경분'으로 다시 보여도 etag 가 같으면 무시합니다.
    echo = google_item(etag="g1", event=ev("가족 저녁"))
    assert make_plan([pair()], NOTHING, delta(echo)).is_empty


def test_etag_changed_but_content_same_only_refreshes_state():
    plan = make_plan([pair()], delta(naver_item(etag="n9")), NOTHING)
    assert plan.actions == []
    assert plan.state_put == [
        Pair("u1", "/cal/u1.ics", "n9", "gid-u1", "g1", content_hash(ev()))
    ]


# ---------------------------------------------------------------- 생성


def test_new_naver_event_is_created_in_google():
    plan = make_plan([], delta(naver_item(uid="new")), NOTHING)
    action = only_action(plan)
    assert (action.op, action.target, action.uid) == (Op.CREATE, Side.GOOGLE, "new")
    assert action.event == ev()


def test_new_google_event_is_created_in_naver():
    action = only_action(make_plan([], NOTHING, delta(google_item(uid="new@google.com"))))
    assert (action.op, action.target) == (Op.CREATE, Side.NAVER)


# ---------------------------------------------------------------- 수정


def test_naver_edit_updates_google():
    changed = naver_item(event=ev("가족 저녁(장소 변경)"))
    action = only_action(make_plan([pair()], delta(changed), NOTHING))
    assert (action.op, action.target) == (Op.UPDATE, Side.GOOGLE)
    assert (action.target_key, action.target_etag) == ("gid-u1", "g1")
    assert action.event.core.summary == "가족 저녁(장소 변경)"


def test_google_edit_updates_naver():
    changed = google_item(event=ev(hour=19))
    action = only_action(make_plan([pair()], NOTHING, delta(changed)))
    assert (action.op, action.target) == (Op.UPDATE, Side.NAVER)
    assert (action.target_key, action.target_etag) == ("/cal/u1.ics", "n1")


def test_same_edit_on_both_sides_needs_no_write():
    same = ev("둘 다 똑같이 고침")
    plan = make_plan([pair()], delta(naver_item(event=same)), delta(google_item(event=same)))
    assert plan.actions == [] and plan.conflicts == []
    assert plan.state_put[0].synced_hash == content_hash(same)
    assert (plan.state_put[0].naver_etag, plan.state_put[0].google_etag) == ("n2", "g2")


# ---------------------------------------------------------------- 충돌


def test_conflict_later_edit_wins_google():
    naver = naver_item(event=ev("네이버에서 고침"), minutes=1)
    google = google_item(event=ev("구글에서 고침"), minutes=5)
    plan = make_plan([pair()], delta(naver), delta(google))
    action = only_action(plan)
    assert (action.op, action.target) == (Op.UPDATE, Side.NAVER)
    assert action.event.core.summary == "구글에서 고침"
    assert action.target_etag == "n2"  # 밀리는 쪽의 '현재' 버전을 덮어씀
    [conflict] = plan.conflicts
    assert conflict.winner is Side.GOOGLE
    assert conflict.lost.core.summary == "네이버에서 고침"  # 밀린 내용은 기록으로 남김


def test_conflict_later_edit_wins_naver():
    naver = naver_item(event=ev("네이버에서 고침"), minutes=9)
    google = google_item(event=ev("구글에서 고침"), minutes=5)
    action = only_action(make_plan([pair()], delta(naver), delta(google)))
    assert action.target is Side.GOOGLE and action.event.core.summary == "네이버에서 고침"


def test_conflict_without_usable_times_uses_tiebreak():
    naver = naver_item(event=ev("네이버"), minutes=3)
    google = google_item(event=ev("구글"), minutes=3)
    assert only_action(make_plan([pair()], delta(naver), delta(google))).target is Side.GOOGLE
    policy = Policy(tiebreak=Side.GOOGLE)
    assert only_action(make_plan([pair()], delta(naver), delta(google), policy)).target is Side.NAVER


def test_conflict_fixed_priority_ignores_times():
    naver = naver_item(event=ev("네이버"), minutes=1)
    google = google_item(event=ev("구글"), minutes=50)
    plan = make_plan([pair()], delta(naver), delta(google), Policy(conflict="naver"))
    assert only_action(plan).event.core.summary == "네이버"


# ---------------------------------------------------------------- 삭제


def test_naver_delete_removes_google_copy():
    action = only_action(make_plan([pair()], delta(deleted=["/cal/u1.ics"]), NOTHING))
    assert (action.op, action.target, action.target_key) == (Op.DELETE, Side.GOOGLE, "gid-u1")
    assert action.target_etag == "g1"


def test_google_delete_removes_naver_copy_and_never_recreates():
    plan = make_plan([pair()], NOTHING, delta(deleted=["gid-u1"]))
    action = only_action(plan)
    assert (action.op, action.target) == (Op.DELETE, Side.NAVER)
    assert not [a for a in plan.actions if a.op is Op.CREATE]  # 되살아나지 않음


def test_deleted_on_both_sides_just_forgets_the_pair():
    plan = make_plan([pair()], delta(deleted=["/cal/u1.ics"]), delta(deleted=["gid-u1"]))
    assert plan.actions == [] and plan.state_drop == ["u1"]


def test_edit_beats_delete():
    edited = naver_item(event=ev("지우지 마세요"))
    action = only_action(make_plan([pair()], delta(edited), delta(deleted=["gid-u1"])))
    assert (action.op, action.target) == (Op.CREATE, Side.GOOGLE)

    edited = google_item(event=ev("지우지 마세요"))
    action = only_action(make_plan([pair()], delta(deleted=["/cal/u1.ics"]), delta(edited)))
    assert (action.op, action.target) == (Op.CREATE, Side.NAVER)


def test_too_many_deletes_block_the_run():
    pairs = [pair(uid=f"u{i}") for i in range(12)]
    gone = delta(deleted=[p.naver_href for p in pairs])
    plan = make_plan(pairs, gone, NOTHING, Policy(max_deletes=10))
    assert plan.blocked and "12건" in plan.blocked
    allowed = Policy(max_deletes=20, max_delete_ratio=1.0)
    assert make_plan(pairs, gone, NOTHING, allowed).blocked is None


def test_deleting_most_of_a_small_calendar_blocks_the_run():
    # 한도(10건)보다 적어도, 일정의 절반 넘게 한꺼번에 사라지면 서버 이상일 수 있습니다.
    pairs = [pair(uid=f"u{i}") for i in range(8)]
    most = delta(deleted=[p.naver_href for p in pairs[:5]])
    assert "8건 가운데 5건" in make_plan(pairs, most, NOTHING).blocked
    few = delta(deleted=[p.naver_href for p in pairs[:3]])
    assert make_plan(pairs, few, NOTHING).blocked is None


# ---------------------------------------------------------------- 읽기 전용 네이버 캘린더


def test_read_only_naver_calendar_is_never_written():
    policy = Policy(readonly_naver=frozenset({"/cal"}))
    edited = google_item(event=ev("구글에서 고침"))
    plan = make_plan([pair()], NOTHING, delta(edited), policy)
    assert plan.actions == [] and len(plan.suppressed) == 1

    plan = make_plan([pair()], NOTHING, delta(deleted=["gid-u1"]), policy)
    assert plan.actions == [] and plan.suppressed[0].op is Op.DELETE


def test_read_only_naver_calendar_wins_conflicts_and_deletes():
    policy = Policy(readonly_naver=frozenset({"/cal"}))
    naver = naver_item(event=ev("네이버"), minutes=1)
    google = google_item(event=ev("구글"), minutes=9)  # 구글이 더 나중이지만
    action = only_action(make_plan([pair()], delta(naver), delta(google), policy))
    assert (action.target, action.event) == (Side.GOOGLE, ev("네이버"))

    gone = delta(deleted=["/cal/u1.ics"])
    action = only_action(make_plan([pair()], gone, delta(google), policy))
    assert (action.op, action.target) == (Op.DELETE, Side.GOOGLE)


def test_new_google_event_still_goes_to_naver_when_another_calendar_is_read_only():
    policy = Policy(readonly_naver=frozenset({"/readonly"}))
    action = only_action(make_plan([], NOTHING, delta(google_item()), policy))
    assert (action.op, action.target) == (Op.CREATE, Side.NAVER)


# ---------------------------------------------------------------- 중복 방지


def test_same_uid_on_both_sides_is_paired_not_duplicated():
    # 상태 파일을 잃어버린 뒤 다시 실행한 상황
    plan = make_plan([], delta(naver_item()), delta(google_item()))
    assert plan.actions == []
    assert plan.state_put == [Pair("u1", "/cal/u1.ics", "n2", "gid-u1", "g2", content_hash(ev()))]


def test_same_uid_with_different_content_is_a_conflict_not_a_duplicate():
    naver = naver_item(event=ev("네이버"), minutes=1)
    google = google_item(event=ev("구글"), minutes=2)
    action = only_action(make_plan([], delta(naver), delta(google)))
    assert (action.op, action.target, action.target_key) == (Op.UPDATE, Side.NAVER, "/cal/u1.ics")


def test_without_history_the_side_where_the_event_was_born_wins():
    # 기록이 없으면 '나중에 고친 쪽'을 믿을 수 없으므로, 처음 만들어진 쪽을 원본으로 봅니다.
    from calsync.ids import google_id_for_uid

    born_in_naver = "n-1@naver.com"
    naver = naver_item(uid=born_in_naver, event=ev("네이버"), minutes=1)
    google = google_item(
        uid=born_in_naver, key=google_id_for_uid(born_in_naver), event=ev("구글"), minutes=9
    )
    action = only_action(make_plan([], delta(naver), delta(google)))
    assert (action.target, action.event) == (Side.GOOGLE, ev("네이버"))

    born_in_google = "abc123def@google.com"
    naver = naver_item(uid=born_in_google, event=ev("네이버"), minutes=9)
    google = google_item(uid=born_in_google, key="abc123def", event=ev("구글"), minutes=1)
    action = only_action(make_plan([], delta(naver), delta(google)))
    assert (action.target, action.event) == (Side.NAVER, ev("구글"))


def test_identical_events_with_different_ids_are_paired():
    # 예전에 내보내기/가져오기로 같은 일정이 양쪽에 따로 들어 있던 경우
    naver = naver_item(uid="naver-uid")
    google = google_item(uid="other@google.com", key="other")
    plan = make_plan([], delta(naver), delta(google))
    assert plan.actions == []
    assert plan.state_put == [
        Pair("naver-uid", "/cal/naver-uid.ics", "n2", "other", "g2", content_hash(ev()))
    ]


def test_event_moved_to_another_path_is_not_deleted():
    moved = naver_item(key="/other-cal/u1.ics", etag="n5")
    plan = make_plan([pair()], delta(moved, deleted=["/cal/u1.ics"]), NOTHING)
    assert plan.actions == []
    assert plan.state_put[0].naver_href == "/other-cal/u1.ics"
    assert plan.state_put[0].naver_etag == "n5"


def test_second_copy_with_same_uid_is_skipped():
    copy = naver_item(key="/other-cal/copy.ics")
    plan = make_plan([pair()], delta(copy), NOTHING)
    assert plan.actions == []
    assert [p.key for p in plan.problems] == ["/other-cal/copy.ics"]


# ---------------------------------------------------------------- 오류 격리


def test_one_broken_event_does_not_stop_the_rest():
    broken_new = naver_item(uid="bad-new", error="반복 규칙(RRULE)을 해석할 수 없습니다")
    broken_old = naver_item(uid="u1", error="시작 시각(DTSTART)이 없습니다")
    fine = naver_item(uid="good")
    plan = make_plan([pair()], delta(broken_new, broken_old, fine), NOTHING)

    action = only_action(plan)
    assert (action.op, action.uid) == (Op.CREATE, "good")
    assert {p.uid for p in plan.problems} == {"bad-new", "u1"}
    assert plan.state_put == [] and plan.state_drop == []  # 실패한 일정은 다음에 다시 시도


# ---------------------------------------------------------------- 단방향 모드


def test_one_way_mode_never_writes_to_naver():
    policy = Policy(direction="naver_to_google")
    plan = make_plan(
        [pair("u1"), pair("u2")],
        delta(naver_item(uid="from-naver", event=ev("네이버에서 만든 일정"))),
        delta(
            google_item(uid="from-google@google.com", event=ev("구글에서 만든 일정")),
            google_item(uid="u1", event=ev("구글에서 고침")),
            deleted=["gid-u2"],
        ),
        policy,
    )
    assert [(a.op, a.target, a.uid) for a in plan.actions] == [
        (Op.CREATE, Side.GOOGLE, "from-naver")
    ]
    assert {(a.op, a.uid) for a in plan.suppressed} == {
        (Op.CREATE, "from-google@google.com"),
        (Op.UPDATE, "u1"),
        (Op.DELETE, "u2"),
    }


def test_one_way_mode_naver_wins_conflicts_and_deletes():
    policy = Policy(direction="naver_to_google")
    naver = naver_item(event=ev("네이버"), minutes=1)
    google = google_item(event=ev("구글"), minutes=50)
    assert only_action(make_plan([pair()], delta(naver), delta(google), policy)).target is Side.GOOGLE

    plan = make_plan([pair()], delta(deleted=["/cal/u1.ics"]), delta(google), policy)
    assert (only_action(plan).op, only_action(plan).target) == (Op.DELETE, Side.GOOGLE)


def test_counts_summarize_the_plan():
    plan = make_plan(
        [pair("u1")],
        delta(naver_item(uid="a"), naver_item(uid="b"), deleted=["/cal/u1.ics"]),
        NOTHING,
    )
    assert plan.counts() == {"google.create": 2, "google.delete": 1}
