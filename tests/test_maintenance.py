"""Tests for maintenance and rebuild safety decisions."""

import json
import time

import pytest

from hanix.maintenance import (
    MaintenanceError,
    MaintenanceGuard,
    NodeDrainCoordinator,
)


class DrainClient:
    """Capture leased maintenance requests and cluster observations."""

    def __init__(self) -> None:
        """Initialize synthetic node manifest and runtime records."""
        self.values: dict[str, bytes] = {
            "/hanix/v1/installed/slave-a": json.dumps(
                {"applications": [{"units": ["web.service"]}]}
            ).encode(),
            "/hanix/v1/nodes/slave-a/session/boot-a": b"1",
            "/hanix/v1/nodes/slave-a/units/web.service": json.dumps(
                {
                    "activeState": "inactive",
                    "released": True,
                    "sessionId": "boot-a",
                    "observedAt": time.time(),
                }
            ).encode(),
        }
        self.lease: object | None = None

    def get(self, key: str) -> bytes | None:
        """Read one synthetic runtime record."""
        return self.values.get(key)

    def get_prefix(self, prefix: str) -> tuple[tuple[str, bytes], ...]:
        """Read sorted runtime records under a prefix."""
        return tuple(
            (key, value)
            for key, value in sorted(self.values.items())
            if key.startswith(prefix)
        )

    def put(self, key: str, value: str, lease: object = None) -> None:
        """Record a value and its lease boundary."""
        self.values[key] = value.encode()
        self.lease = lease

    def grant_lease(self, ttl: int) -> object:
        """Return a stable lease marker for the requested lifetime."""
        assert ttl == 7200
        return "drain-lease"

    def revoke_lease(self, lease: object) -> None:
        """Remove keys attached to the released synthetic lease."""
        assert lease == "drain-lease"
        self.values.pop("/hanix/v1/maintenance/nodes/slave-a", None)


class TestMaintenanceGuard:
    """Verify safe retention, blocking, and incompatible generation drain."""

    def test_maintenance_and_generation_rules(self) -> None:
        """Do not claim maintenance nodes or activate old specifications."""
        guard = MaintenanceGuard()
        assert (
            guard.decide(
                maintenance=True,
                assigned=False,
                healthy=False,
                current_digest="a",
                target_digest="a",
            ).action
            == "block"
        )
        assert (
            guard.decide(
                maintenance=False,
                assigned=True,
                healthy=True,
                current_digest="a",
                target_digest="a",
            ).action
            == "retain"
        )
        assert (
            guard.decide(
                maintenance=False,
                assigned=True,
                healthy=True,
                current_digest="a",
                target_digest="b",
            ).action
            == "drain"
        )


class TestNodeDrainCoordinator:
    """Require fresh stopped observations and release the maintenance lease."""

    def test_waits_for_release_then_clears_the_lease(self) -> None:
        """Drain a worker only after every managed unit is proven inactive."""
        client = DrainClient()
        coordinator = NodeDrainCoordinator(client, timeout=0.1, poll_interval=0.001)
        request = coordinator.begin("slave-a")
        assert request.units == ("web.service",)
        coordinator.wait(request)
        coordinator.finish(request)
        assert "/hanix/v1/maintenance/nodes/slave-a" not in client.values

    def test_missing_or_active_unit_blocks_the_rebuild(self) -> None:
        """Fail closed when the node lacks fresh release evidence."""
        client = DrainClient()
        client.values.pop("/hanix/v1/nodes/slave-a/units/web.service")
        coordinator = NodeDrainCoordinator(client, timeout=0)
        request = coordinator.begin("slave-a")
        with pytest.raises(MaintenanceError, match="timed out"):
            coordinator.wait(request)
        coordinator.finish(request)
