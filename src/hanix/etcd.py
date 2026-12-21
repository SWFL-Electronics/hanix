"""Typed boundary for the maintained etcd v3 Python client."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, cast

import etcd3  # type: ignore[import-untyped]


class EtcdError(RuntimeError):
    """Identify an unavailable or invalid etcd operation."""


@dataclass(frozen=True)
class EtcdEndpoint:
    """Describe one etcd client endpoint."""

    host: str
    port: int = 2379


@dataclass(frozen=True)
class EtcdEvent:
    """Represent one decoded etcd watch event."""

    key: str
    value: bytes | None
    event_type: str
    revision: int


class EtcdClient:
    """Provide bounded, failover-aware operations against etcd v3."""

    def __init__(
        self,
        endpoints: Sequence[EtcdEndpoint],
        *,
        timeout: float = 5.0,
        ca_cert: str | None = None,
        cert_cert: str | None = None,
        cert_key: str | None = None,
    ) -> None:
        """Store endpoints and verified TLS material for future connections."""
        if not endpoints:
            raise ValueError("at least one etcd endpoint is required")
        if timeout <= 0:
            raise ValueError("etcd timeout must be positive")
        self._endpoints = tuple(endpoints)
        self._timeout = timeout
        self._tls = {
            "ca_cert": ca_cert,
            "cert_cert": cert_cert,
            "cert_key": cert_key,
        }
        self._client: Any = None

    def connect(self) -> None:
        """Connect to the first reachable endpoint, preserving TLS verification."""
        errors: list[str] = []
        for endpoint in self._endpoints:
            try:
                client = etcd3.client(
                    host=endpoint.host,
                    port=endpoint.port,
                    timeout=self._timeout,
                    **self._tls,
                )
                client.status()
                self._client = client
                return
            except Exception as error:
                errors.append(f"{endpoint.host}:{endpoint.port}: {error}")
        raise EtcdError("no etcd endpoint is reachable: " + "; ".join(errors))

    def close(self) -> None:
        """Close the active client and discard its connection state."""
        if self._client is not None:
            self._client.close()
            self._client = None

    def grant_lease(self, ttl: int) -> Any:
        """Grant a lease through the connected etcd client."""
        return self._require_client().lease(ttl)

    def put(self, key: str, value: str, lease: Any | None = None) -> None:
        """Write one key, optionally attaching its ephemeral lease."""
        self._require_client().put(key, value, lease=lease)

    def get(self, key: str) -> bytes | None:
        """Read one key and return its value when present."""
        value, _ = self._require_client().get(key)
        return cast(bytes | None, value)

    def get_prefix(self, prefix: str) -> tuple[tuple[str, bytes], ...]:
        """Return decoded key/value records under one etcd prefix."""
        records = self._require_client().get_prefix(prefix)
        return tuple((metadata.key.decode(), value) for value, metadata in records)

    def renew_lease(self, lease: Any) -> None:
        """Renew a lease once and fail if etcd rejects the renewal."""
        lease.refresh()

    def revoke_lease(self, lease: Any) -> None:
        """Revoke a lease and remove its attached keys."""
        lease.revoke()

    def compare_and_swap(self, key: str, expected_version: int, value: str) -> bool:
        """Put a value only when the key has the expected etcd version."""
        client = self._require_client()
        compare = client.transactions.version(key) == expected_version
        success, _ = client.transaction(
            compare=[compare],
            success=[client.transactions.put(key, value)],
            failure=[],
        )
        return bool(success)

    def put_if_absent(self, key: str, value: str, lease: Any) -> bool:
        """Create a lease-bound key only when no owner currently exists."""
        client = self._require_client()
        compare = client.transactions.version(key) == 0
        success, _ = client.transaction(
            compare=[compare],
            success=[client.transactions.put(key, value, lease=lease)],
            failure=[],
        )
        return bool(success)

    def assign_if_leader(
        self,
        assignment_key: str,
        assignment_value: str,
        owner_key: str,
        owner_value: str,
        leadership_key: str,
        leadership_value: str,
        lease: Any,
    ) -> bool:
        """Atomically create an assignment and durable last-owner record."""
        client = self._require_client()
        compares = [
            client.transactions.value(leadership_key) == leadership_value,
            client.transactions.version(assignment_key) == 0,
        ]
        success, _ = client.transaction(
            compare=compares,
            success=[
                client.transactions.put(assignment_key, assignment_value, lease=lease),
                client.transactions.put(owner_key, owner_value),
            ],
            failure=[],
        )
        return bool(success)

    def replace_assignment_if_leader(
        self,
        key: str,
        expected: bytes | None,
        value: str,
        owner_key: str,
        leadership_session: str,
        lease: Any,
    ) -> bool:
        """Replace one assignment only while the expected leader and value hold."""
        client = self._require_client()
        previous = (
            client.transactions.version(key) == 0
            if expected is None
            else client.transactions.value(key) == expected
        )
        success, _ = client.transaction(
            compare=[
                previous,
                client.transactions.value("/hanix/v1/leadership/controller")
                == leadership_session,
            ],
            success=[
                client.transactions.put(key, value, lease=lease),
                client.transactions.put(owner_key, value),
            ],
            failure=[],
        )
        return bool(success)

    def delete_assignment_if_leader(
        self, key: str, expected: bytes, leadership_session: str
    ) -> bool:
        """Delete one released assignment only under the same leader and value."""
        client = self._require_client()
        success, _ = client.transaction(
            compare=[
                client.transactions.value(key) == expected,
                client.transactions.value("/hanix/v1/leadership/controller")
                == leadership_session,
            ],
            success=[client.transactions.delete(key)],
            failure=[],
        )
        return bool(success)

    def delete_owner_if_leader(
        self, key: str, expected: bytes, leadership_session: str
    ) -> bool:
        """Delete one released durable owner under a value and leader fence."""
        client = self._require_client()
        success, _ = client.transaction(
            compare=[
                client.transactions.value(key) == expected,
                client.transactions.value("/hanix/v1/leadership/controller")
                == leadership_session,
            ],
            success=[client.transactions.delete(key)],
            failure=[],
        )
        return bool(success)

    def watch(self, prefix: str, revision: int = 0) -> Iterator[EtcdEvent]:
        """Yield prefix events from a requested revision for reconnect callers."""
        client = self._require_client()
        events, cancel = client.watch_prefix(prefix, start_revision=revision or None)
        try:
            for event in events:
                key = event.key.decode()
                value = getattr(event, "value", None)
                yield EtcdEvent(
                    key, value, event.__class__.__name__, event.mod_revision
                )
        finally:
            cancel()

    def _require_client(self) -> Any:
        """Return the active client or report that connection is required."""
        if self._client is None:
            raise EtcdError("etcd client is not connected")
        return self._client
