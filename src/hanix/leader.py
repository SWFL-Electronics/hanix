"""Lease-bound HaNix controller leader election."""

from dataclasses import dataclass
from typing import Any, Protocol


class LeadershipClient(Protocol):
    """Define the etcd lease and atomic claim operations for election."""

    def grant_lease(self, ttl: int) -> Any:
        """Grant a lease for one leadership session."""

    def renew_lease(self, lease: Any) -> None:
        """Renew the current leadership lease."""

    def revoke_lease(self, lease: Any) -> None:
        """Revoke the current leadership lease."""

    def put_if_absent(self, key: str, value: str, lease: Any) -> bool:
        """Atomically claim an unowned election key."""

    def get(self, key: str) -> bytes | None:
        """Read the current election owner."""


@dataclass(frozen=True)
class Leadership:
    """Describe the elected controller identity and session."""

    controller_id: str
    session_id: str


class LeaderElector:
    """Acquire and renew one lease-bound controller leadership record."""

    def __init__(
        self, client: LeadershipClient, controller_id: str, session_id: str
    ) -> None:
        """Store the etcd boundary and immutable controller session identity."""
        if not controller_id or not session_id:
            raise ValueError("controller and session identities are required")
        self._client = client
        self._leadership = Leadership(controller_id, session_id)
        self._lease: Any | None = None
        self._key = "/hanix/v1/leadership/controller"

    @property
    def session_id(self) -> str:
        """Return the immutable session value used in leadership comparisons."""
        return self._leadership.session_id

    @property
    def lease(self) -> Any:
        """Return the active leadership lease for fenced assignments."""
        if self._lease is None:
            raise RuntimeError("controller does not hold leadership")
        return self._lease

    def acquire(self, ttl: int = 15) -> bool:
        """Atomically claim the controller key under a fresh lease."""
        self._lease = self._client.grant_lease(ttl)
        claimed = self._client.put_if_absent(
            self._key, self._leadership.session_id, self._lease
        )
        if not claimed:
            self._lease = None
        return claimed

    def renew(self) -> None:
        """Renew leadership or fail closed when this elector is not leader."""
        if self._lease is None:
            raise RuntimeError("controller does not hold leadership")
        owner = self._client.get(self._key)
        if owner != self._leadership.session_id.encode():
            self._lease = None
            raise RuntimeError("controller leadership was lost")
        self._client.renew_lease(self._lease)

    def release(self) -> None:
        """Release leadership so a replacement can acquire it immediately."""
        lease, self._lease = self._lease, None
        if lease is not None:
            try:
                self._client.revoke_lease(lease)
            except Exception:
                # Expired or already revoked leases need no further cleanup.
                # In particular, shutdown must not mask the leadership error.
                pass
