"""Maintenance and rebuild safety decisions for singleton ownership."""

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol, cast


class MaintenanceClient(Protocol):
    """Define the leased etcd operations required for a node drain."""

    def get(self, key: str) -> bytes | None:
        """Read one runtime record."""

    def get_prefix(self, prefix: str) -> tuple[tuple[str, bytes], ...]:
        """Read records below a runtime prefix."""

    def put(self, key: str, value: str, lease: Any = None) -> None:
        """Write one runtime record."""

    def grant_lease(self, ttl: int) -> Any:
        """Create an expiring maintenance lease."""

    def revoke_lease(self, lease: Any) -> None:
        """Remove an expiring maintenance lease."""


class MaintenanceError(RuntimeError):
    """Identify a drain that cannot be proven safe."""


@dataclass(frozen=True)
class DrainRequest:
    """Record the node and managed units covered by one leased drain."""

    node_id: str
    units: tuple[str, ...]
    lease: Any | None


@dataclass(frozen=True)
class MaintenanceDecision:
    """Describe whether a node may accept or switch an assignment."""

    action: str
    reason: str


class MaintenanceGuard:
    """Prevent unsafe claims and incompatible activation during maintenance."""

    def decide(
        self,
        *,
        maintenance: bool,
        assigned: bool,
        healthy: bool,
        current_digest: str,
        target_digest: str,
    ) -> MaintenanceDecision:
        """Preserve healthy ownership and block incompatible old generations."""
        if maintenance and not assigned:
            return MaintenanceDecision("block", "node is in maintenance")
        if assigned and healthy and current_digest == target_digest:
            return MaintenanceDecision("retain", "healthy compatible owner retained")
        if assigned and current_digest != target_digest:
            return MaintenanceDecision(
                "drain", "incompatible generation requires drain"
            )
        return MaintenanceDecision("allow", "assignment may proceed")


class NodeDrainCoordinator:
    """Exclude a node, wait for generation-bound release, then clear the drain."""

    _node_id = re.compile(r"^[a-z][a-z0-9-]*[a-z0-9]$|^[a-z]$")

    def __init__(
        self,
        client: MaintenanceClient,
        *,
        timeout: float = 180.0,
        poll_interval: float = 2.0,
        observation_age: float = 45.0,
    ) -> None:
        """Store the etcd boundary and bounded drain timing policy."""
        self._client = client
        self._timeout = timeout
        self._poll_interval = poll_interval
        self._observation_age = observation_age

    def begin(self, node_id: str) -> DrainRequest:
        """Lease a maintenance request after reading the installed app contract."""
        if not self._node_id.fullmatch(node_id):
            raise MaintenanceError("node identity is invalid")
        installed_raw = self._client.get(f"/hanix/v1/installed/{node_id}")
        if installed_raw is None:
            raise MaintenanceError("installed node manifest is unavailable")
        try:
            manifest = cast(dict[str, object], json.loads(installed_raw))
        except (json.JSONDecodeError, TypeError) as error:
            raise MaintenanceError("installed node manifest is invalid") from error
        applications = manifest.get("applications")
        if not isinstance(applications, list):
            raise MaintenanceError("installed node manifest lacks applications")
        units: set[str] = set()
        for application in applications:
            if not isinstance(application, dict) or not isinstance(
                application.get("units"), list
            ):
                raise MaintenanceError("installed application units are invalid")
            for unit in application["units"]:
                if not isinstance(unit, str) or not unit.endswith(".service"):
                    raise MaintenanceError("installed unit identity is invalid")
                units.add(unit)
        if not units:
            return DrainRequest(node_id, (), None)
        key = f"/hanix/v1/maintenance/nodes/{node_id}"
        if self._client.get(key) is not None:
            raise MaintenanceError("node already has an active maintenance request")
        lease = self._client.grant_lease(7200)
        self._client.put(
            key,
            json.dumps({"state": "draining", "requestedAt": time.time()}),
            lease=lease,
        )
        return DrainRequest(node_id, tuple(sorted(units)), lease)

    def wait(self, request: DrainRequest) -> None:
        """Wait until assignments and all declared units have fresh release proof."""
        if request.lease is None:
            return
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            if self._released(request):
                return
            time.sleep(self._poll_interval)
        raise MaintenanceError("node drain timed out without complete release proof")

    def finish(self, request: DrainRequest) -> None:
        """Revoke the lease so the controller can schedule the node again."""
        if request.lease is not None:
            self._client.revoke_lease(request.lease)

    def _released(self, request: DrainRequest) -> bool:
        """Require no current owner and fresh inactive observations for every unit."""
        for _, assignment_raw in self._client.get_prefix("/hanix/v1/assignments/"):
            try:
                assignment = json.loads(assignment_raw)
            except json.JSONDecodeError:
                return False
            if (
                isinstance(assignment, dict)
                and assignment.get("node_id") == request.node_id
            ):
                return False
        sessions = self._client.get_prefix(
            f"/hanix/v1/nodes/{request.node_id}/session/"
        )
        current_sessions = {key.rsplit("/", 1)[1] for key, _ in sessions}
        if len(current_sessions) != 1:
            return False
        session = next(iter(current_sessions))
        for unit in request.units:
            unit_raw = self._client.get(
                f"/hanix/v1/nodes/{request.node_id}/units/{unit}"
            )
            if unit_raw is None:
                return False
            try:
                observation = json.loads(unit_raw)
            except json.JSONDecodeError:
                return False
            observed_at = (
                observation.get("observedAt") if isinstance(observation, dict) else None
            )
            if not (
                isinstance(observation, dict)
                and observation.get("activeState") in {"inactive", "dead", "failed"}
                and observation.get("released") is True
                and observation.get("sessionId") == session
                and isinstance(observed_at, (int, float))
                and time.time() - observed_at <= self._observation_age
            ):
                return False
        return True
