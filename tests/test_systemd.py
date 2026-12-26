"""Tests for the systemd unit authorization boundary."""

import asyncio

import pytest

from hanix.systemd import SystemdAdapter, SystemdError, UnitState


class FakeBackend:
    """Provide deterministic unit lifecycle behavior."""

    def __init__(self) -> None:
        """Initialize operation history."""
        self.operations: list[tuple[str, str]] = []

    async def state(self, unit: str) -> UnitState:
        """Return a running fake state."""
        self.operations.append(("state", unit))
        return UnitState(unit, "active", "running", "success")

    async def start(self, unit: str) -> None:
        """Record a start request."""
        self.operations.append(("start", unit))

    async def reset_failed(self, unit: str) -> None:
        """Record a failed-state reset."""
        self.operations.append(("reset_failed", unit))

    async def stop(self, unit: str) -> None:
        """Record a stop request."""
        self.operations.append(("stop", unit))


class TestSystemdAdapter:
    """Verify authorized lifecycle operations and denied arbitrary units."""

    def test_lifecycle_and_state(self) -> None:
        """Read, start, and stop only the declared unit."""
        backend = FakeBackend()
        adapter = SystemdAdapter({"hanix-fixture.service"}, backend)

        async def exercise() -> UnitState:
            """Run one authorized lifecycle sequence."""
            state = await adapter.state("hanix-fixture.service")
            await adapter.start("hanix-fixture.service")
            await adapter.reset_failed("hanix-fixture.service")
            await adapter.stop("hanix-fixture.service")
            return state

        state = asyncio.run(exercise())
        assert state.substate == "running"
        assert [operation[0] for operation in backend.operations] == [
            "state",
            "start",
            "reset_failed",
            "stop",
        ]

    def test_arbitrary_unit_is_rejected(self) -> None:
        """Reject an undeclared unit before the backend sees it."""
        adapter = SystemdAdapter(set(), FakeBackend())
        with pytest.raises(SystemdError, match="not declaratively authorized"):
            asyncio.run(adapter.start("sshd.service"))
