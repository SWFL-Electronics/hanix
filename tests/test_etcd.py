"""Tests for the etcd client boundary."""

from dataclasses import dataclass

import pytest

from hanix.etcd import EtcdClient, EtcdEndpoint, EtcdError


@dataclass
class FakeLease:
    """Record lease lifecycle calls."""

    refreshed: bool = False
    revoked: bool = False

    def refresh(self) -> None:
        """Record a renewal request."""
        self.refreshed = True

    def revoke(self) -> None:
        """Record a revoke request."""
        self.revoked = True


class FakeTransactions:
    """Provide the transaction expressions used by the adapter."""

    def version(self, key: str) -> "FakeComparison":
        """Return a comparable version expression."""
        return FakeComparison("version", key)

    def value(self, key: str) -> "FakeComparison":
        """Return a value comparison expression."""
        return FakeComparison("value", key)

    def put(self, key: str, value: str, lease: object = None) -> tuple[object, ...]:
        """Return a put operation."""
        return ("put", key, value, lease) if lease is not None else ("put", key, value)


class FakeComparison:
    """Represent an etcd comparison until its expected value is supplied."""

    def __init__(self, operation: str, key: str) -> None:
        """Store comparison kind and key."""
        self.operation = operation
        self.key = key

    def __eq__(self, expected: object) -> tuple[str, str, str, object]:
        """Build a stable inspectable comparison expression."""
        return ("compare", self.operation, self.key, expected)


class FakeClient:
    """Expose the etcd methods needed to test adapter behavior."""

    def __init__(self) -> None:
        """Initialize fake state."""
        self.transactions = FakeTransactions()
        self.lease_value = FakeLease()
        self.closed = False

    def status(self) -> None:
        """Accept a health check."""

    def close(self) -> None:
        """Record client closure."""
        self.closed = True

    def lease(self, ttl: int) -> FakeLease:
        """Return the fake lease."""
        assert ttl == 30
        return self.lease_value

    def transaction(self, **kwargs: object) -> tuple[bool, object]:
        """Return a successful transaction result."""
        assert kwargs["compare"] == [False]
        return True, None


class TestEtcdClient:
    """Verify endpoint selection and coordination operation boundaries."""

    def test_failover_and_lease_lifecycle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Skip a failed endpoint and preserve lease lifecycle calls."""
        clients = [FakeClient()]

        def create(**kwargs: object) -> FakeClient:
            """Fail the first endpoint and return the second client."""
            if kwargs["host"] == "bad":
                raise OSError("offline")
            return clients[0]

        monkeypatch.setattr("hanix.etcd.etcd3.client", create)
        client = EtcdClient((EtcdEndpoint("bad"), EtcdEndpoint("good")))
        client.connect()
        lease = client.grant_lease(30)
        client.renew_lease(lease)
        client.revoke_lease(lease)
        assert lease.refreshed
        assert lease.revoked

    def test_disconnected_operations_fail_closed(self) -> None:
        """Reject coordination writes before an authenticated connection exists."""
        client = EtcdClient((EtcdEndpoint("node"),))
        with pytest.raises(EtcdError, match="not connected"):
            client.compare_and_swap("/hanix/v1/key", 0, "value")

    def test_assignment_update_is_leader_fenced_and_persists_owner(self) -> None:
        """Keep owner history durable while leasing assignment state."""

        class TransactionClient(FakeClient):
            """Capture transaction arguments for the assignment CAS."""

            def transaction(self, **kwargs: object) -> tuple[bool, object]:
                """Return the compare result and retain the exact operations."""
                self.transaction_arguments = kwargs
                return True, None

        client = EtcdClient((EtcdEndpoint("node"),))
        raw = TransactionClient()
        client._client = raw
        lease = object()
        assert client.replace_assignment_if_leader(
            "/hanix/v1/assignments/web",
            None,
            '{"instance":"web"}',
            "/hanix/v1/owners/web",
            "leader-session",
            lease,
        )
        transaction = raw.transaction_arguments
        assert transaction["compare"] == [
            ("compare", "version", "/hanix/v1/assignments/web", 0),
            (
                "compare",
                "value",
                "/hanix/v1/leadership/controller",
                "leader-session",
            ),
        ]
        assert transaction["success"] == [
            (
                "put",
                "/hanix/v1/assignments/web",
                '{"instance":"web"}',
                lease,
            ),
            ("put", "/hanix/v1/owners/web", '{"instance":"web"}'),
        ]
