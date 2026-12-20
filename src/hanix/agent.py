"""Node registration and lease-backed heartbeat operations."""

import json
import uuid
from dataclasses import dataclass
from typing import Any, Protocol


class HeartbeatClient(Protocol):
    """Define the etcd operations required by node heartbeat logic."""

    def grant_lease(self, ttl: int) -> Any:
        """Grant a lease for the node session."""

    def renew_lease(self, lease: Any) -> None:
        """Renew the node session lease."""

    def put(self, key: str, value: str, lease: Any | None = None) -> None:
        """Write a durable or lease-bound record."""


@dataclass(frozen=True)
class NodeRegistration:
    """Describe durable node identity and its current boot session."""

    node_id: str
    hostname: str
    role: str
    groups: tuple[str, ...]
    boot_id: str
    address: str = ""


class NodeHeartbeat:
    """Publish durable identity and ephemeral session state through etcd."""

    def __init__(self, client: HeartbeatClient, registration: NodeRegistration) -> None:
        """Store the etcd boundary and immutable node registration."""
        self._client = client
        self._registration = registration
        self._lease: Any | None = None
        self._session_id: str | None = None

    def register(self, ttl: int = 30) -> str:
        """Persist identity and create a new lease-bound session."""
        self._lease = self._client.grant_lease(ttl)
        self._session_id = str(uuid.uuid4())
        identity = {
            "nodeId": self._registration.node_id,
            "hostname": self._registration.hostname,
            "role": self._registration.role,
            "groups": self._registration.groups,
            "address": self._registration.address,
        }
        self._client.put(
            f"/hanix/v1/nodes/{self._registration.node_id}/identity",
            json.dumps(identity, sort_keys=True),
        )
        self._write_session()
        return self._session_id

    def heartbeat(self) -> None:
        """Renew the lease and refresh only the current session record."""
        if self._lease is None or self._session_id is None:
            raise RuntimeError("node must register before heartbeating")
        self._client.renew_lease(self._lease)
        self._write_session()

    def _write_session(self) -> None:
        """Write the current boot/session record under the ephemeral lease."""
        assert self._lease is not None and self._session_id is not None
        payload = {
            "sessionId": self._session_id,
            "bootId": self._registration.boot_id,
        }
        self._client.put(
            f"/hanix/v1/nodes/{self._registration.node_id}/session/{self._session_id}",
            json.dumps(payload, sort_keys=True),
            lease=self._lease,
        )
