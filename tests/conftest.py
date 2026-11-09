from __future__ import annotations

from datetime import datetime, timezone

import pytest

from aiops_common.envelope import validate_card
from aiops_common.rca_client import RcaClient

T0 = datetime(2026, 11, 9, 5, 20, tzinfo=timezone.utc)


class FakeRcaTransport:
    """RCA 대신 카드를 받아 두고, 봉투 검사 · incident_id 발급만 흉내 낸다."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.fail_times = 0
        self._n = 0

    async def call(self, tool, card):
        self.calls.append((tool, card))
        if self.fail_times:
            self.fail_times -= 1
            raise TimeoutError("rca down")
        errors = validate_card(card)
        if errors:
            return {"accepted": False, "reply_to": card["msg_id"], "error": {"code": "invalid_envelope", "message": errors}}
        if tool == "report_verification":
            return {"accepted": True}
        incident = card.get("incident_id")
        if incident is None:
            self._n += 1
            incident = f"INC-20261109-{self._n:03d}"
        return {"accepted": True, "reply_to": card["msg_id"], "incident_id": incident, "level": 1, "attached": card.get("incident_id") is not None}

    def cards(self, tool=None):
        return [c for t, c in self.calls if tool is None or t == tool]


class Clock:
    def __init__(self, now: datetime = T0):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def rca_transport():
    return FakeRcaTransport()


@pytest.fixture
def rca(rca_transport):
    return RcaClient(rca_transport, timeout_s=1)


@pytest.fixture
def clock():
    return Clock()
