"""Maintenance and rebuild safety decisions for singleton ownership."""

import json
import os
import re
import shlex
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


class MaintenanceRunner(Protocol):
    """Define the strict remote command boundary for legacy node fencing."""

    def run(self, arguments: tuple[str, ...]) -> str:
        """Run one bounded command against a verified node."""


class MaintenanceError(RuntimeError):
    """Identify a drain that cannot be proven safe."""


@dataclass(frozen=True)
class DrainRequest:
    """Record the node and managed units covered by one leased drain."""

    node_id: str
    units: tuple[str, ...]
    lease: Any | None
    target: str = ""
    user: str = "moss"
    legacy_assignments: tuple[dict[str, object], ...] = ()
    legacy_idle: bool = False


@dataclass(frozen=True)
class MaintenanceDecision:
    """Describe whether a node may accept or switch an assignment."""

    action: str
    reason: str


class RemoteNodeFencer:
    """Inspect and stop legacy workloads over strict, noninteractive SSH."""

    _target = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*$")
    _user = re.compile(r"^[a-z_][a-z0-9_-]*$")
    _unit = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@_.:-]*\.service$")

    def __init__(self, runner: MaintenanceRunner) -> None:
        """Store the injected command boundary."""
        self._runner = runner

    def verify_inactive(self, target: str, user: str, units: tuple[str, ...]) -> bool:
        """Require units and their activation dependents to be inactive."""
        self._validate(target, user, units)
        managed = set(units)
        linked_units: set[str] = set()
        for unit in units:
            output = self._remote(
                target,
                user,
                f"systemctl show --no-pager {shlex.quote(unit)} "
                "-p ActiveState -p WantedBy -p RequiredBy -p Triggers -p TriggeredBy",
            )
            fields = dict(
                line.split("=", 1) for line in output.splitlines() if "=" in line
            )
            if fields.get("ActiveState") not in {"inactive", "dead", "failed"}:
                return False
            for name in ("WantedBy", "RequiredBy", "Triggers", "TriggeredBy"):
                linked_units.update(
                    related
                    for related in fields.get(name, "").split()
                    if related not in managed
                )
        for unit in sorted(linked_units):
            output = self._remote(
                target,
                user,
                f"systemctl show --no-pager {shlex.quote(unit)} -p ActiveState",
            )
            fields = dict(
                line.split("=", 1) for line in output.splitlines() if "=" in line
            )
            if fields.get("ActiveState") not in {"inactive", "dead", "failed"}:
                return False
        return True

    def stop_legacy(self, target: str, user: str, units: tuple[str, ...]) -> bool:
        """Stop legacy units and agent, then verify every process is inactive."""
        self._validate(target, user, units)
        for unit in units:
            try:
                self._remote(
                    target,
                    user,
                    "sudo -n /run/current-system/sw/bin/systemctl stop "
                    f"{shlex.quote(unit)}",
                )
            except Exception:
                if not self.verify_inactive(target, user, (unit,)):
                    raise
        self._remote(
            target,
            user,
            "sudo -n /run/current-system/sw/bin/systemctl stop hanix-agent.service",
        )
        return self.verify_inactive(target, user, units) and self._agent_inactive(
            target, user
        )

    def start_agent(self, target: str, user: str) -> None:
        """Restore agent participation before clearing a legacy drain lease."""
        self._validate(target, user, ())
        self._remote(
            target,
            user,
            "sudo -n /run/current-system/sw/bin/systemctl start hanix-agent.service",
        )

    def _agent_inactive(self, target: str, user: str) -> bool:
        """Confirm the legacy agent cannot restart a relinquished workload."""
        output = self._remote(
            target,
            user,
            "systemctl show --no-pager hanix-agent.service -p ActiveState",
        )
        return output.strip() in {"ActiveState=inactive", "ActiveState=failed"}

    def _remote(self, target: str, user: str, command: str) -> str:
        """Execute one command with strict host-key verification."""
        return self._runner.run(
            (
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                f"{user}@{target}",
                command,
            )
        )

    def _validate(self, target: str, user: str, units: tuple[str, ...]) -> None:
        """Reject untrusted remote identities and malformed unit names."""
        if not self._target.fullmatch(target) or not self._user.fullmatch(user):
            raise MaintenanceError("legacy drain target is invalid")
        if any(not self._unit.fullmatch(unit) for unit in units):
            raise MaintenanceError("legacy drain unit identity is invalid")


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
    """Exclude a node, wait for generation-bound release or fencing, then resume."""

    _node_id = re.compile(r"^[a-z][a-z0-9-]*[a-z0-9]$|^[a-z]$")

    def __init__(
        self,
        client: MaintenanceClient,
        fencer: RemoteNodeFencer | None = None,
        *,
        timeout: float = 180.0,
        poll_interval: float = 2.0,
        observation_age: float = 45.0,
    ) -> None:
        """Store the etcd boundary and bounded drain timing policy."""
        self._client = client
        self._fencer = fencer
        self._timeout = timeout
        self._poll_interval = poll_interval
        self._observation_age = observation_age

    def begin(
        self,
        node_id: str,
        target: str = "",
        user: str = "moss",
        target_units: tuple[str, ...] = (),
        active_system: str | None = None,
    ) -> DrainRequest:
        """Lease a maintenance request after reading the installed app contract."""
        if not self._node_id.fullmatch(node_id):
            raise MaintenanceError("node identity is invalid")
        installed_raw = self._client.get(f"/hanix/v1/installed/{node_id}")
        legacy = installed_raw is None
        if installed_raw is not None and active_system is not None:
            try:
                installed = cast(dict[str, object], json.loads(installed_raw))
            except (json.JSONDecodeError, TypeError) as error:
                raise MaintenanceError("installed node manifest is invalid") from error
            legacy = installed.get("systemRevision") != os.path.basename(active_system)
        if legacy:
            units = set(target_units)
        else:
            assert installed_raw is not None
            units = self._installed_units(installed_raw)
        assignments = self._assignments(node_id)
        units.update(
            cast(str, assignment["unit"])
            for assignment in assignments
            if isinstance(assignment.get("unit"), str)
        )
        if legacy and self._fencer is None and assignments:
            raise MaintenanceError("assigned node drain verifier is unavailable")
        if legacy and self._fencer is None and units:
            raise MaintenanceError("legacy node drain verifier is unavailable")
        if not units and not assignments:
            return DrainRequest(node_id, (), None, target, user)
        key = f"/hanix/v1/maintenance/nodes/{node_id}"
        if self._client.get(key) is not None:
            raise MaintenanceError("node already has an active maintenance request")
        lease = self._client.grant_lease(7200)
        try:
            self._client.put(
                key,
                json.dumps({"state": "draining", "requestedAt": time.time()}),
                lease=lease,
            )
            if legacy and not assignments:
                if self._assignments(node_id):
                    raise MaintenanceError("legacy node gained an owner during drain")
                if (
                    units
                    and self._fencer is not None
                    and not self._fencer.verify_inactive(
                        target, user, tuple(sorted(units))
                    )
                ):
                    raise MaintenanceError("legacy node has active or linked app units")
        except Exception:
            self._client.revoke_lease(lease)
            raise
        return DrainRequest(
            node_id,
            tuple(sorted(units)),
            lease,
            target,
            user,
            assignments if legacy else (),
            legacy and not assignments,
        )

    def wait(self, request: DrainRequest) -> None:
        """Wait until assignments and all declared units have fresh release proof."""
        if request.lease is None:
            return
        deadline = time.monotonic() + self._timeout
        if request.legacy_assignments:
            self._fence_legacy(request, deadline)
        while time.monotonic() < deadline:
            if request.legacy_idle:
                released = not self._assignments(request.node_id) and (
                    not request.units
                    or (
                        self._fencer is not None
                        and self._fencer.verify_inactive(
                            request.target, request.user, request.units
                        )
                    )
                )
            else:
                released = self._released(request)
            if released:
                return
            time.sleep(self._poll_interval)
        raise MaintenanceError("node drain timed out without complete release proof")

    def finish(self, request: DrainRequest) -> None:
        """Revoke the lease so the controller can schedule the node again."""
        if request.lease is not None:
            if request.legacy_assignments and self._fencer is not None:
                self._fencer.start_agent(request.target, request.user)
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
        if request.legacy_assignments:
            return self._legacy_release_proven(request)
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
                and (
                    observation.get("released") is True
                    or observation.get("fenced") is True
                )
                and observation.get("sessionId") == session
                and isinstance(observed_at, (int, float))
                and time.time() - observed_at <= self._observation_age
            ):
                return False
        return True

    def _installed_units(self, installed_raw: bytes) -> set[str]:
        """Decode the installed app-unit contract and reject malformed records."""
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
        return units

    def _assignments(self, node_id: str) -> tuple[dict[str, object], ...]:
        """Read live assignments and durable owners that require a safe fence."""
        assignments: list[dict[str, object]] = []
        instances: set[str] = set()
        for _, raw in self._client.get_prefix("/hanix/v1/assignments/"):
            try:
                value = json.loads(raw)
            except json.JSONDecodeError as error:
                raise MaintenanceError("legacy assignment record is invalid") from error
            if not isinstance(value, dict) or value.get("node_id") != node_id:
                continue
            if not all(
                isinstance(value.get(field), expected)
                for field, expected in (
                    ("instance", str),
                    ("unit", str),
                    ("session_id", str),
                    ("generation", int),
                )
            ):
                raise MaintenanceError("legacy owner lacks generation-bound identity")
            assignments.append(cast(dict[str, object], value))
            instances.add(cast(str, value["instance"]))
        for _, raw in self._client.get_prefix("/hanix/v1/owners/"):
            try:
                value = json.loads(raw)
            except json.JSONDecodeError as error:
                raise MaintenanceError("durable owner record is invalid") from error
            if (
                not isinstance(value, dict)
                or value.get("node_id") != node_id
                or value.get("instance") in instances
            ):
                continue
            if not all(
                isinstance(value.get(field), expected)
                for field, expected in (
                    ("instance", str),
                    ("unit", str),
                    ("session_id", str),
                    ("generation", int),
                )
            ):
                raise MaintenanceError("durable owner lacks generation-bound identity")
            assignments.append(cast(dict[str, object], value))
        return tuple(assignments)

    def _fence_legacy(self, request: DrainRequest, deadline: float) -> None:
        """Stop a legacy owner only after the new controller has revoked it."""
        if self._fencer is None:
            raise MaintenanceError("legacy node drain verifier is unavailable")
        while time.monotonic() < deadline:
            revoking = all(
                self._assignment_revoking(cast(str, assignment["instance"]))
                for assignment in request.legacy_assignments
            )
            if revoking:
                break
            time.sleep(self._poll_interval)
        else:
            raise MaintenanceError("controller did not begin legacy owner release")
        units = tuple(
            sorted(
                {
                    cast(str, assignment["unit"])
                    for assignment in request.legacy_assignments
                }
            )
        )
        if not self._fencer.stop_legacy(request.target, request.user, units):
            raise MaintenanceError("legacy owner fencing could not be verified")
        observed_at = time.time()
        for assignment in request.legacy_assignments:
            instance = cast(str, assignment["instance"])
            unit = cast(str, assignment["unit"])
            session = cast(str, assignment["session_id"])
            generation = cast(int, assignment["generation"])
            self._client.put(
                f"/hanix/v1/nodes/{request.node_id}/units/{unit}",
                json.dumps(
                    {
                        "activeState": "inactive",
                        "ready": False,
                        "released": True,
                        "sessionId": session,
                        "generation": generation,
                        "observedAt": observed_at,
                    },
                    sort_keys=True,
                ),
            )
            self._client.put(
                f"/hanix/v1/nodes/{request.node_id}/apps/{instance}",
                json.dumps(
                    {
                        "status": "stopped",
                        "released": True,
                        "sessionId": session,
                        "ownerSessionId": session,
                        "generation": generation,
                        "observedAt": observed_at,
                    },
                    sort_keys=True,
                ),
            )

    def _assignment_revoking(self, instance: str) -> bool:
        """Confirm that the current leader has revoked one legacy assignment."""
        raw = self._client.get(f"/hanix/v1/assignments/{instance}")
        if raw is None:
            return True
        try:
            assignment = json.loads(raw)
        except json.JSONDecodeError:
            return False
        return (
            isinstance(assignment, dict)
            and assignment.get("desiredState") == "revoking"
        )

    def _legacy_release_proven(self, request: DrainRequest) -> bool:
        """Require each fenced proof to match its exact legacy session/generation."""
        for assignment in request.legacy_assignments:
            instance = cast(str, assignment["instance"])
            session = cast(str, assignment["session_id"])
            generation = cast(int, assignment["generation"])
            raw = self._client.get(f"/hanix/v1/nodes/{request.node_id}/apps/{instance}")
            if raw is None:
                return False
            try:
                proof = json.loads(raw)
            except json.JSONDecodeError:
                return False
            observed_at = proof.get("observedAt") if isinstance(proof, dict) else None
            if not (
                isinstance(proof, dict)
                and proof.get("released") is True
                and proof.get("sessionId") == session
                and proof.get("ownerSessionId") == session
                and proof.get("generation") == generation
                and isinstance(observed_at, (int, float))
                and time.time() - observed_at <= self._observation_age
            ):
                return False
        return True
