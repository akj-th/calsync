"""모든 테스트에 공통으로 적용되는 설정."""

import pytest


@pytest.fixture(autouse=True)
def no_retry_waiting(monkeypatch):
    """일시적 오류 뒤의 '잠깐 쉬었다 다시 보내기'에서 실제로 기다리지 않게 합니다."""
    monkeypatch.setattr("calsync.dav.time.sleep", lambda seconds: None)
