"""동기화 상태 저장.

상태 파일에는 "지난번에 양쪽이 일치했을 때"의 기록이 들어 있습니다. 이 기록이 있어야
'새로 생긴 일정'과 '한쪽에서 지운 일정'을 구분할 수 있습니다(삭제한 일정이 되살아나지
않는 이유). 파일을 잃어버려도 일정은 UID 로 다시 짝지어지므로 중복은 생기지 않습니다.

기록은 구글 캘린더별로 따로 둡니다(네이버 캘린더 하나 ↔ 구글 캘린더 하나).
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .config import LOCAL_DIR
from .planner import Pair

STATE_PATH = LOCAL_DIR / "state.json"
ENCRYPTED_PATH = LOCAL_DIR / "state.enc"
_VERSION = 2
_MAX_CONFLICT_NOTES = 50


class StateError(Exception):
    """상태 파일을 읽을 수 없을 때."""


@dataclass
class State:
    """구글 캘린더 하나(와 그 짝인 네이버 캘린더)에 대한 기록."""

    google_calendar_id: str = ""
    pairs: dict[str, Pair] = field(default_factory=dict)  # uid → 짝
    google_sync_token: str = ""  # 구글의 '지난번 이후 바뀐 것만' 조회용 토큰
    # 지난 실행이 깔끔하게 끝나지 않았으면 True: 다음에는 구글 전체를 다시 확인합니다.
    google_dirty: bool = True
    # 충돌로 밀려난 내용의 기록(복구용). 최근 것만 남깁니다.
    conflicts: list[dict] = field(default_factory=list)

    def note_conflict(self, note: dict) -> None:
        self.conflicts.append(note)
        del self.conflicts[:-_MAX_CONFLICT_NOTES]


def _section_payload(state: State) -> dict:
    return {
        "google_calendar_id": state.google_calendar_id,
        "google_sync_token": state.google_sync_token,
        "google_dirty": state.google_dirty,
        "pairs": [asdict(state.pairs[uid]) for uid in sorted(state.pairs)],
        "conflicts": state.conflicts,
    }


def _section_from(payload: dict) -> State:
    pairs = [Pair(**entry) for entry in payload.get("pairs", [])]
    return State(
        google_calendar_id=payload.get("google_calendar_id", ""),
        pairs={pair.uid: pair for pair in pairs},
        google_sync_token=payload.get("google_sync_token", ""),
        google_dirty=bool(payload.get("google_dirty", True)),
        conflicts=list(payload.get("conflicts", [])),
    )


def dump_states(states: dict[str, State]) -> str:
    payload = {
        "version": _VERSION,
        "calendars": [_section_payload(states[key]) for key in sorted(states)],
    }
    return json.dumps(payload, ensure_ascii=False, indent=1)


def parse_states(text: str) -> dict[str, State]:
    try:
        payload = json.loads(text)
        version = payload.get("version")
        if version == 1:  # 구글 캘린더 하나만 쓰던 예전 형식
            sections = [_section_from(payload)]
        elif version == _VERSION:
            sections = [_section_from(entry) for entry in payload.get("calendars", [])]
        else:
            raise StateError(f"알 수 없는 상태 파일 버전입니다: {version}")
        return {state.google_calendar_id: state for state in sections}
    except StateError:
        raise
    except Exception as exc:  # noqa: BLE001 - 깨진 파일은 원인과 무관하게 같은 안내
        raise StateError("상태 파일이 깨져 있어 읽을 수 없습니다.") from exc


class FileStateStore:
    """모든 캘린더의 기록을 로컬 파일 하나에 저장합니다."""

    def __init__(self, path: Path = STATE_PATH) -> None:
        self.path = path

    def _read(self) -> str | None:
        """저장된 내용(평문). 파일이 없으면 None."""
        if not self.path.exists():
            return None
        return self.path.read_text(encoding="utf-8")

    def _write(self, text: str) -> bytes:
        return text.encode("utf-8")

    def load_all(self) -> dict[str, State]:
        text = self._read()
        return parse_states(text) if text is not None else {}

    def save_all(self, states: dict[str, State]) -> None:
        text = dump_states(states)
        if self._read() == text:
            return  # 바뀐 것이 없으면 파일을 건드리지 않습니다
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_bytes(self._write(text))
        os.replace(temporary, self.path)  # 쓰다가 끊겨도 기존 파일이 깨지지 않게

    def section(self, google_calendar_id: str) -> "SectionStore":
        return SectionStore(self, google_calendar_id)


class EncryptedFileStateStore(FileStateStore):
    """기록을 암호화해서 저장합니다.

    자동 실행(GitHub Actions)에서는 기록 파일이 공개 저장소에 올라가므로, 일정 UID 나
    충돌 기록(제목 포함)이 남에게 보이지 않도록 열쇠(STATE_KEY)로 잠급니다.
    """

    def __init__(self, path: Path = ENCRYPTED_PATH, key: str = "") -> None:
        super().__init__(path)
        try:
            self._box = Fernet(key.encode("ascii"))
        except Exception as exc:  # noqa: BLE001 - 형식이 틀린 열쇠는 원인과 무관하게 같은 안내
            raise StateError(
                "STATE_KEY 값이 올바르지 않습니다. `.env` 에서 STATE_KEY 줄을 지우고 "
                "`uv run calsync secret` 을 다시 실행하면 새로 만들어집니다."
            ) from exc
        self.unreadable = False  # 파일은 있는데 이 열쇠로 열 수 없었는지

    def _read(self) -> str | None:
        if not self.path.exists():
            return None
        try:
            return self._box.decrypt(self.path.read_bytes()).decode("utf-8")
        except (InvalidToken, ValueError):
            # 열쇠가 바뀌었거나 파일이 깨진 경우: 기록이 없는 것으로 보고 새로 시작합니다.
            # 일정은 UID 로 다시 짝지어지므로 중복은 생기지 않습니다.
            self.unreadable = True
            return None

    def _write(self, text: str) -> bytes:
        return self._box.encrypt(text.encode("utf-8"))


def open_state_store(key: str = "", directory: Path = LOCAL_DIR) -> FileStateStore:
    """열쇠가 있으면 암호화된 저장소를, 없으면 평문 저장소를 엽니다."""
    plain = FileStateStore(directory / STATE_PATH.name)
    if not key:
        return plain
    store = EncryptedFileStateStore(directory / ENCRYPTED_PATH.name, key)
    if not store.path.exists() and plain.path.exists():
        # 평문으로 쓰던 기록이 있으면 암호화된 파일로 옮깁니다.
        store.save_all(plain.load_all())
        plain.path.unlink()
    return store


class SectionStore:
    """상태 파일 가운데 구글 캘린더 하나에 해당하는 부분."""

    def __init__(self, file: FileStateStore, google_calendar_id: str) -> None:
        self.file, self.google_calendar_id = file, google_calendar_id

    def load(self) -> State:
        found = self.file.load_all().get(self.google_calendar_id)
        return found if found is not None else State(google_calendar_id=self.google_calendar_id)

    def save(self, state: State) -> None:
        states = self.file.load_all()
        states[self.google_calendar_id] = state
        self.file.save_all(states)
