"""명령줄 진입점. 사용법: uv run calsync <명령>"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Callable

from . import __version__
from .config import (
    ConfigError,
    calendar_map,
    default_timezone,
    google_config,
    legacy_single_calendar,
    load_env,
    naver_config,
    remove_env_value,
    save_calendar_map,
    save_env_value,
    state_key,
    sync_settings,
)


# 종료 코드: 0 정상 / 1 일시적 오류(네트워크 등) / 2 일부 일정 실패·안전장치로 중단 /
# 3 설정·로그인 문제(사람이 고쳐야 함). 자동 실행은 3 을 받으면 스스로 멈춥니다.
EXIT_PARTIAL = 2
EXIT_NEEDS_SETUP = 3

# 자동 실행(GitHub)으로 넘겨야 하는 설정 항목
_DEPLOY_KEYS = (
    "NAVER_ID",
    "NAVER_APP_PASSWORD",
    "NAVER_CALDAV_URL",
    "NAVER_CALENDARS",
    "SYNC_DIRECTION",
    "SYNC_CONFLICT",
    "SYNC_MAX_DELETES",
    "SYNC_TIMEZONE",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_REFRESH_TOKEN",
    "CALENDAR_MAP",
    "STATE_KEY",
)


def _in_github_actions() -> bool:
    """공개된 실행 기록이 남는 환경인지. 그렇다면 이름·제목 같은 내용은 출력하지 않습니다."""
    return os.environ.get("GITHUB_ACTIONS") == "true"


def _guarded(command: Callable[[argparse.Namespace], int]) -> Callable[[argparse.Namespace], int]:
    """예상할 수 있는 오류를 한국어 안내로 바꿔 보여 줍니다."""

    def run(args: argparse.Namespace) -> int:
        import httpx

        from .dav import DavError
        from .engine import SyncError
        from .google_api import GoogleError
        from .google_auth import GoogleAuthError
        from .naver import LoginFailed, NaverError
        from .probe import ProbeFailed
        from .state import StateError

        try:
            return command(args)
        except (ConfigError, LoginFailed, GoogleAuthError) as exc:
            # 설정이나 로그인 정보를 사람이 고쳐야 하는 문제: 다시 실행해도 해결되지 않습니다.
            print(f"\n중단: {exc}", file=sys.stderr)
            return EXIT_NEEDS_SETUP
        except SyncError as exc:
            print(f"\n중단: {exc}", file=sys.stderr)
            if exc.detail and not _in_github_actions():
                print(exc.detail, file=sys.stderr)
        except (ProbeFailed, StateError, NaverError, GoogleError) as exc:
            print(f"\n중단: {exc}", file=sys.stderr)
        except DavError as exc:
            print(
                f"\n중단: 네이버 서버가 요청을 거절했습니다 ({exc.method}, HTTP {exc.status})",
                file=sys.stderr,
            )
        except httpx.HTTPError as exc:
            print(f"\n중단: 네트워크 오류가 발생했습니다 ({type(exc).__name__})", file=sys.stderr)
        return 1

    return run


@_guarded
def _cmd_probe(args: argparse.Namespace) -> int:
    from .probe import run_probe

    run_probe(
        naver_config(),
        default_tz=default_timezone(),
        write_target=args.write_test,
        sample=args.sample,
    )
    return 0


@_guarded
def _cmd_auth(args: argparse.Namespace) -> int:
    from .dav import DavClient
    from .engine import google_calendar_name, select_calendars
    from .google_api import GoogleCalendar, GoogleError
    from .google_auth import GoogleAuthError, login, refresh_access_token
    from .ids import naver_calendar_id
    from .naver import Naver, find_calendar

    config, naver = google_config(for_login=True), naver_config()
    settings = sync_settings()
    access_token = None
    if config.refresh_token and not args.relogin:
        # 이미 로그인해 둔 적이 있으면 브라우저를 다시 열지 않고 이어서 진행합니다.
        try:
            access_token = refresh_access_token(config)
            print("이미 로그인되어 있어 브라우저 로그인은 건너뜁니다. (다시 로그인하려면 --relogin)")
        except GoogleAuthError:
            access_token = None
    if access_token is None:
        tokens = login(config)
        save_env_value("GOOGLE_REFRESH_TOKEN", tokens["refresh_token"])
        print("로그인 성공: 리프레시 토큰을 .env 의 GOOGLE_REFRESH_TOKEN 에 저장했습니다.")
        access_token = tokens["access_token"]

    with DavClient(naver.url, naver.user, naver.password) as dav:
        calendars = select_calendars(Naver(dav, naver.user), settings)

    mapping = calendar_map()
    legacy_id, legacy_name = legacy_single_calendar()
    if not mapping and legacy_id and legacy_name:
        # 예전 방식(구글 캘린더 하나에 모으기)에서 넘어오는 경우: 이미 만들어 둔 구글
        # 캘린더를, 그때 '쓰기 캘린더'로 지정했던 네이버 캘린더의 짝으로 삼습니다.
        target = find_calendar(calendars, legacy_name, by_number=False)
        if target is not None:
            mapping[naver_calendar_id(target.href)] = legacy_id

    print("\n네이버 캘린더마다 짝이 되는 구글 캘린더를 준비합니다.")
    with GoogleCalendar(access_token) as google:
        for calendar in calendars:
            key = naver_calendar_id(calendar.href)
            existing = None
            if key in mapping:
                try:
                    existing = google.get_calendar(mapping[key])
                except GoogleError:
                    existing = None  # 접근할 수 없는 캘린더는 없는 것으로 보고 새로 만듭니다
            if existing is not None:
                print(f"  그대로 사용  네이버 '{calendar.name}'  ↔  구글 '{existing.get('summary', '')}'")
                continue
            name = google_calendar_name(calendar.name)
            created = google.create_calendar(
                name, default_timezone(), "네이버 캘린더와 자동으로 동기화되는 캘린더입니다 (calsync)."
            )
            mapping[key] = created["id"]
            save_calendar_map(mapping)  # 중간에 멈춰도 만든 캘린더를 잃지 않게 바로 기록
            print(f"  새로 만듦    네이버 '{calendar.name}'  ↔  구글 '{name}'")
    save_calendar_map(mapping)
    for legacy in ("GOOGLE_CALENDAR_ID", "NAVER_WRITE_CALENDAR"):
        if legacy in os.environ:
            remove_env_value(legacy)

    print("\n구글 캘린더의 이름과 색은 구글 캘린더 화면에서 자유롭게 바꿔도 됩니다(연결은 유지됩니다).")
    print("다음 단계: uv run calsync sync --dry-run")
    return 0


@_guarded
def _cmd_sync(args: argparse.Namespace) -> int:
    from .dav import DavClient
    from .engine import sync_all
    from .google_api import GoogleCalendar
    from .google_auth import refresh_access_token
    from .naver import Naver
    from .state import EncryptedFileStateStore, open_state_store

    naver, google_cfg, settings = naver_config(), google_config(), sync_settings()
    mapping = _require_calendar_map()
    store = open_state_store(state_key())
    # 공개 저장소의 실행 기록에는 일정 제목·캘린더 이름을 남기지 않습니다.
    details = not args.quiet and not _in_github_actions()
    access_token = refresh_access_token(google_cfg)
    with DavClient(naver.url, naver.user, naver.password) as dav:
        outcomes = sync_all(
            Naver(dav, naver.user),
            lambda calendar_id: GoogleCalendar(access_token, calendar_id),
            store,
            settings,
            mapping,
            details=details,
            dry_run=args.dry_run,
            allow_deletes=args.allow_deletes,
        )
    if isinstance(store, EncryptedFileStateStore) and store.unreadable:
        print(
            "참고: 저장돼 있던 동기화 기록을 열 수 없어(열쇠가 바뀌었거나 파일 손상) 새로 "
            "만들었습니다. 일정은 UID 로 다시 짝지어지므로 중복은 생기지 않습니다."
        )
    return 0 if all(outcome.ok for outcome in outcomes) else EXIT_PARTIAL


@_guarded
def _cmd_review(args: argparse.Namespace) -> int:
    """일정을 목록으로 보고 골라서 지우는 화면을 엽니다."""
    import time
    import webbrowser

    from .dav import DavClient
    from .google_api import GoogleCalendar
    from .google_auth import refresh_access_token
    from .naver import Naver
    from .review import Review, make_server
    from .state import open_state_store

    naver, settings, mapping = naver_config(), sync_settings(), calendar_map()
    try:
        google_cfg = google_config() if mapping else None
    except ConfigError:
        google_cfg = None  # 구글 연결 전이라면 네이버만 정리합니다

    cached = {"token": "", "since": 0.0}

    def open_google(calendar_id: str) -> GoogleCalendar:
        # 접근 토큰은 1시간짜리라, 화면을 오래 열어 둔 경우를 대비해 40분마다 새로 받습니다.
        if not cached["token"] or time.monotonic() - cached["since"] > 2400:
            cached["token"] = refresh_access_token(google_cfg)
            cached["since"] = time.monotonic()
        return GoogleCalendar(cached["token"], calendar_id)

    with DavClient(naver.url, naver.user, naver.password) as dav:
        review = Review(
            Naver(dav, naver.user),
            open_google if google_cfg else None,
            open_state_store(state_key()),
            settings,
            mapping,
        )
        print("네이버에서 일정을 읽는 중…")
        review.load()
        server, url = make_server(review)
        print(f"일정 {len(review.rows)}건을 읽었습니다. 브라우저에서 목록 화면을 엽니다.")
        print("창이 열리지 않으면 아래 주소를 브라우저 주소창에 붙여 넣으세요.\n")
        print(url)
        print("\n끝내려면 화면 오른쪽 위의 '끝내기'를 누르거나, 이 터미널에서 Ctrl+C 를 누르세요.")
        if not args.no_browser:
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001 - 브라우저를 못 열어도 주소로 들어갈 수 있음
                pass
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    print("끝냈습니다.")
    return 0


def _require_calendar_map() -> dict[str, str]:
    mapping = calendar_map()
    if not mapping:
        raise ConfigError(
            "네이버 캘린더와 구글 캘린더의 연결 정보(CALENDAR_MAP)가 없습니다.\n"
            "먼저 `uv run calsync auth` 를 실행하세요."
        )
    return mapping


def _copy_to_clipboard(text: str) -> bool:
    """글자를 클립보드에 넣습니다. 지원하지 않는 환경이면 False."""
    import subprocess

    if sys.platform == "win32":
        command, data = ["clip"], text.encode("utf-16")
    elif sys.platform == "darwin":
        command, data = ["pbcopy"], text.encode("utf-8")
    else:
        return False
    try:
        subprocess.run(command, input=data, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


@_guarded
def _cmd_secret(args: argparse.Namespace) -> int:
    """자동 실행(GitHub Actions)에 넣을 설정 묶음을 만듭니다."""
    from cryptography.fernet import Fernet

    from .config import LOCAL_DIR

    naver_config(), google_config(), sync_settings(), _require_calendar_map()
    if not state_key():
        # 동기화 기록을 잠그는 열쇠. 한 번 만들면 계속 같은 것을 씁니다.
        save_env_value("STATE_KEY", Fernet.generate_key().decode("ascii"))
        print("동기화 기록을 암호화할 열쇠(STATE_KEY)를 새로 만들어 .env 에 저장했습니다.")
    lines = [f"{name}={os.environ[name].strip()}" for name in _DEPLOY_KEYS if os.environ.get(name, "").strip()]
    text = "\n".join(lines) + "\n"

    if not args.to_file and _copy_to_clipboard(text):
        print(f"설정 {len(lines)}줄을 클립보드에 복사했습니다. (화면에는 표시하지 않습니다)")
        where = "Secret 칸에 붙여 넣기(Ctrl+V)"
    else:
        target = LOCAL_DIR / "github-secret.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        print(f"설정 {len(lines)}줄을 파일로 저장했습니다: {target}")
        print("이 파일에는 비밀번호와 토큰이 들어 있습니다. 붙여 넣은 뒤 꼭 지우세요.")
        where = "Secret 칸에 이 파일의 내용을 전부 붙여 넣기"
    print(
        "\nGitHub 저장소 → Settings → Secrets and variables → Actions → New repository secret\n"
        "  Name  : CALSYNC_ENV\n"
        f"  Secret: {where}\n"
        "→ Add secret"
    )
    print("\n나중에 `.env` 를 바꾸면(예: 다시 로그인, 양방향 전환) 이 명령을 다시 실행해 같은 Secret 을 덮어쓰세요.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="calsync", description="네이버 캘린더 ↔ 구글 캘린더 동기화"
    )
    parser.add_argument("--version", action="version", version=f"calsync {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="<명령>")

    probe = commands.add_parser("probe", help="네이버 캘린더 연결을 점검합니다(읽기 전용)")
    probe.add_argument(
        "--write-test",
        metavar="캘린더",
        help="이 캘린더(번호 또는 이름)에 테스트 일정을 만들었다가 지워 쓰기 권한을 확인합니다",
    )
    probe.add_argument(
        "--sample",
        type=int,
        default=0,
        metavar="N",
        help="캘린더당 변환을 점검할 일정 수(기본 0 = 전체)",
    )
    probe.set_defaults(run=_cmd_probe)

    auth = commands.add_parser(
        "auth",
        help="구글에 로그인하고, 네이버 캘린더마다 짝이 되는 구글 캘린더를 준비합니다",
    )
    auth.add_argument(
        "--relogin",
        action="store_true",
        help="이미 로그인되어 있어도 브라우저 로그인을 처음부터 다시 합니다",
    )
    auth.set_defaults(run=_cmd_auth)

    sync = commands.add_parser("sync", help="동기화를 한 번 실행합니다")
    sync.add_argument(
        "--dry-run",
        action="store_true",
        help="무엇을 추가·수정·삭제할지 보여 주기만 하고 실제로는 아무것도 바꾸지 않습니다",
    )
    sync.add_argument(
        "--quiet", action="store_true", help="일정 제목과 캘린더 이름을 화면에 표시하지 않습니다"
    )
    sync.add_argument(
        "--allow-deletes",
        action="store_true",
        help="한꺼번에 많은 일정을 지우려 할 때 걸리는 안전장치를 이번 한 번만 끕니다",
    )
    sync.set_defaults(run=_cmd_sync)

    review = commands.add_parser(
        "review", help="모든 일정을 목록으로 보고, 골라서 지우는 화면을 엽니다"
    )
    review.add_argument(
        "--no-browser", action="store_true", help="브라우저를 자동으로 열지 않고 주소만 보여 줍니다"
    )
    review.set_defaults(run=_cmd_review)

    secret = commands.add_parser(
        "secret", help="자동 실행(GitHub)에 넣을 설정 묶음을 클립보드에 복사합니다"
    )
    secret.add_argument(
        "--to-file",
        action="store_true",
        help="클립보드 대신 .calsync/github-secret.txt 파일로 저장합니다",
    )
    secret.set_defaults(run=_cmd_secret)
    return parser


def main(argv: list[str] | None = None) -> int:
    # 화면에 표시할 수 없는 문자가 섞여 있어도 프로그램이 멈추지 않게 합니다.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    load_env()
    args = build_parser().parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
