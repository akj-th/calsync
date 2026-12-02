"""설정 읽기. 비밀 정보는 코드가 아니라 환경 변수(.env, GitHub Secrets)에 둡니다."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv, set_key, unset_key

DEFAULT_NAVER_URL = "https://caldav.calendar.naver.com"

# 점검 리포트·상태 파일 등 로컬 실행 결과를 두는 폴더(.gitignore 에 포함)
LOCAL_DIR = Path(".calsync")


class ConfigError(Exception):
    """설정이 빠졌거나 잘못됐을 때. 메시지를 그대로 사용자에게 보여 줍니다."""


@dataclass(frozen=True)
class NaverConfig:
    url: str
    user: str
    password: str


def load_env() -> None:
    """현재 폴더의 .env 를 읽습니다. 이미 설정된 환경 변수는 덮어쓰지 않습니다."""
    load_dotenv(Path.cwd() / ".env", override=False)


def _get(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def naver_config() -> NaverConfig:
    user = _get("NAVER_ID")
    password = _get("NAVER_APP_PASSWORD")
    missing = [n for n, v in (("NAVER_ID", user), ("NAVER_APP_PASSWORD", password)) if not v]
    if missing:
        raise ConfigError(
            "네이버 접속 정보가 비어 있습니다: " + ", ".join(missing) + "\n"
            ".env 파일을 열어 값을 채운 뒤 다시 실행하세요."
        )
    if user.lower().endswith("@naver.com"):
        user = user[: -len("@naver.com")]  # 아이디만 사용
    return NaverConfig(
        url=(_get("NAVER_CALDAV_URL") or DEFAULT_NAVER_URL).rstrip("/"),
        user=user,
        password=password,
    )


def default_timezone() -> str:
    return _get("SYNC_TIMEZONE") or "Asia/Seoul"


@dataclass(frozen=True)
class GoogleConfig:
    client_id: str
    client_secret: str
    refresh_token: str = ""


def google_config(*, for_login: bool = False) -> GoogleConfig:
    """구글 접속 정보. `for_login` 이면 로그인에 필요한 두 값만 확인합니다."""
    config = GoogleConfig(
        client_id=_get("GOOGLE_CLIENT_ID"),
        client_secret=_get("GOOGLE_CLIENT_SECRET"),
        refresh_token=_get("GOOGLE_REFRESH_TOKEN"),
    )
    missing = [
        name
        for name, value in (
            ("GOOGLE_CLIENT_ID", config.client_id),
            ("GOOGLE_CLIENT_SECRET", config.client_secret),
        )
        if not value
    ]
    if missing:
        raise ConfigError(
            "구글 접속 정보가 비어 있습니다: " + ", ".join(missing) + "\n"
            "Google Cloud Console 에서 '데스크톱 앱' OAuth 클라이언트를 만들고, 그 ID 와\n"
            "보안 비밀번호를 .env 파일에 넣은 뒤 다시 실행하세요(README 참고)."
        )
    if not for_login and not config.refresh_token:
        raise ConfigError(
            "구글 로그인이 아직 끝나지 않았습니다(GOOGLE_REFRESH_TOKEN 이 비어 있음).\n"
            "먼저 `uv run calsync auth` 를 실행하세요."
        )
    return config


def calendar_map() -> dict[str, str]:
    """{네이버 캘린더 ID: 구글 캘린더 ID}. 네이버 캘린더 하나가 구글 캘린더 하나와 짝입니다.

    `.env` 의 CALENDAR_MAP 에 `네이버ID=구글ID,네이버ID=구글ID` 형태로 들어 있고,
    `calsync auth` 가 자동으로 만들고 고칩니다.
    """
    mapping: dict[str, str] = {}
    for chunk in _get("CALENDAR_MAP").split(","):
        naver_id, sep, google_id = chunk.partition("=")
        if sep and naver_id.strip() and google_id.strip():
            mapping[naver_id.strip()] = google_id.strip()
    return mapping


def state_key() -> str:
    """동기화 기록을 암호화하는 열쇠. 비어 있으면 기록을 평문으로 둡니다(내 컴퓨터 전용)."""
    return _get("STATE_KEY")


def save_calendar_map(mapping: dict[str, str], path: Path | None = None) -> None:
    save_env_value("CALENDAR_MAP", ",".join(f"{n}={g}" for n, g in mapping.items()), path)


def legacy_single_calendar() -> tuple[str, str]:
    """예전 방식(구글 캘린더 하나에 모두 모으기)의 설정: (구글 캘린더 ID, 네이버 캘린더 이름)."""
    return _get("GOOGLE_CALENDAR_ID"), _get("NAVER_WRITE_CALENDAR")


DIRECTIONS = ("naver_to_google", "both")


@dataclass(frozen=True)
class SyncSettings:
    direction: str = "naver_to_google"  # naver_to_google | both
    calendars: tuple[str, ...] = ()  # 동기화할 네이버 캘린더 이름. 비면 전부
    conflict: str = "latest"  # latest | naver | google
    max_deletes: int = 10
    timezone: str = "Asia/Seoul"


def sync_settings() -> SyncSettings:
    direction = (_get("SYNC_DIRECTION") or "naver_to_google").lower()
    if direction not in DIRECTIONS:
        raise ConfigError(
            f"SYNC_DIRECTION 값이 올바르지 않습니다: {direction}\n"
            "naver_to_google(네이버→구글) 또는 both(양방향) 중 하나를 쓰세요."
        )
    conflict = (_get("SYNC_CONFLICT") or "latest").lower()
    if conflict not in ("latest", "naver", "google"):
        raise ConfigError("SYNC_CONFLICT 는 latest, naver, google 중 하나여야 합니다.")
    raw_limit = _get("SYNC_MAX_DELETES") or "10"
    if not raw_limit.isdigit():
        raise ConfigError("SYNC_MAX_DELETES 는 0 이상의 숫자여야 합니다.")
    return SyncSettings(
        direction=direction,
        calendars=tuple(name.strip() for name in _get("NAVER_CALENDARS").split(",") if name.strip()),
        conflict=conflict,
        max_deletes=int(raw_limit),
        timezone=default_timezone(),
    )


def save_env_value(name: str, value: str, path: Path | None = None) -> None:
    """`.env` 의 한 항목을 바꿔 적습니다(로그인으로 받은 토큰 저장용)."""
    target = path or Path.cwd() / ".env"
    if not target.exists():
        target.write_text("", encoding="utf-8")
    set_key(str(target), name, value, quote_mode="never", encoding="utf-8")
    os.environ[name] = value


def remove_env_value(name: str, path: Path | None = None) -> None:
    """더 이상 쓰지 않는 항목을 `.env` 에서 지웁니다."""
    target = path or Path.cwd() / ".env"
    if target.exists():
        unset_key(str(target), name, quote_mode="never", encoding="utf-8")
    os.environ.pop(name, None)
