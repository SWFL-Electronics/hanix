"""Tests for node registration and heartbeat state."""

from hanix.agent import NodeHeartbeat, NodeRegistration


class FakeLease:
    """Record lease refreshes for the heartbeat test."""

    def __init__(self) -> None:
        """Initialize refresh count."""
        self.refreshes = 0

    def refresh(self) -> None:
        """Record one renewal."""
        self.refreshes += 1


class FakeClient:
    """Capture registration writes without replacing the agent logic."""

    def __init__(self) -> None:
        """Initialize writes and lease."""
        self.lease = FakeLease()
        self.writes: list[tuple[str, str, object]] = []

    def grant_lease(self, ttl: int) -> FakeLease:
        """Return the fake lease."""
        assert ttl == 30
        return self.lease

    def renew_lease(self, lease: FakeLease) -> None:
        """Renew the expected lease."""
        lease.refresh()

    def put(self, key: str, value: str, lease: object = None) -> None:
        """Capture one key write."""
        self.writes.append((key, value, lease))


class TestNodeHeartbeat:
    """Verify durable identity and ephemeral session separation."""

    def test_register_and_heartbeat(self) -> None:
        """Write identity once and renew the session lease."""
        client = FakeClient()
        heartbeat = NodeHeartbeat(
            client,
            NodeRegistration(
                "node-a", "host-a", "slave", ("workers",), "boot-1", "192.0.2.7"
            ),
        )
        session_id = heartbeat.register()
        heartbeat.heartbeat()
        assert client.lease.refreshes == 1
        assert client.writes[0][0].endswith("/identity")
        assert '"address": "192.0.2.7"' in client.writes[0][1]
        assert client.writes[1][0].endswith(f"/session/{session_id}")
        assert client.writes[1][2] is client.lease
