"""Tests for maintenance and rebuild safety decisions."""

import json
import time

import pytest

from hanix.maintenance import (
    MaintenanceError,
    MaintenanceGuard,
    NodeDrainCoordinator,
    RemoteNodeFencer,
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
        self.remove_assignment_after_release = False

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
        if self.remove_assignment_after_release and "/apps/" in key:
            self.values.pop("/hanix/v1/assignments/web", None)

    def grant_lease(self, ttl: int) -> object:
        """Return a stable lease marker for the requested lifetime."""
        assert ttl == 7200
        return "drain-lease"

    def revoke_lease(self, lease: object) -> None:
        """Remove keys attached to the released synthetic lease."""
        assert lease == "drain-lease"
        self.values.pop("/hanix/v1/maintenance/nodes/slave-a", None)


class FakeFencer:
    """Verify and stop synthetic legacy units at the remote command boundary."""

    def __init__(self, safe: bool = True) -> None:
        """Store the state returned by remote inspection and stop operations."""
        self.safe = safe
        self.stopped: list[tuple[str, ...]] = []
        self.started: list[tuple[str, str]] = []

    def verify_inactive(self, target: str, user: str, units: tuple[str, ...]) -> bool:
        """Return a deterministic unit-state result."""
        return self.safe

    def stop_legacy(self, target: str, user: str, units: tuple[str, ...]) -> bool:
        """Record the unit set and report whether fencing completed."""
        self.stopped.append(units)
        return self.safe

    def start_agent(self, target: str, user: str) -> None:
        """Record restoration of the legacy node agent."""
        self.started.append((target, user))


class FencerRunner:
    """Capture SSH arguments and return inactive systemd properties."""

    def __init__(self) -> None:
        """Initialize command trace."""
        self.calls: list[tuple[str, ...]] = []

    def run(self, arguments: tuple[str, ...]) -> str:
        """Return deterministic systemd state for every remote query."""
        self.calls.append(arguments)
        if arguments[-1].startswith("systemctl show"):
            if "hanix-agent.service" in arguments[-1]:
                return "ActiveState=inactive\n"
            return (
                "ActiveState=inactive\nWantedBy=\nRequiredBy=\n"
                "Triggers=\nTriggeredBy=\n"
            )
        return ""


class MissingUnitRunner(FencerRunner):
    """Simulate a removed systemd unit during an authorized drain."""

    def run(self, arguments: tuple[str, ...]) -> str:
        """Reject stopping an absent unit while allowing its state inspection."""
        if (
            arguments[-1]
            == "sudo -n /run/current-system/sw/bin/systemctl stop web.service"
        ):
            self.calls.append(arguments)
            raise RuntimeError("Unit web.service not loaded")
        return super().run(arguments)


class LinkedUnitRunner(FencerRunner):
    """Report a stopped dependency with an optional active requiring unit."""

    def __init__(self, related_state: str) -> None:
        """Store the state returned for the related target."""
        super().__init__()
        self.related_state = related_state

    def run(self, arguments: tuple[str, ...]) -> str:
        """Return dependency relationships and their live target state."""
        self.calls.append(arguments)
        if "postgresql.target" in arguments[-1]:
            return f"ActiveState={self.related_state}\n"
        if arguments[-1].startswith("systemctl show"):
            return (
                "ActiveState=inactive\nWantedBy=\nRequiredBy=postgresql.target\n"
                "Triggers=\nTriggeredBy=\n"
            )
        return ""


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

    def test_fresh_fenced_failed_unit_proves_release(self) -> None:
        """Accept a current agent's fenced proof for a failed, inactive unit."""
        client = DrainClient()
        client.values["/hanix/v1/nodes/slave-a/units/web.service"] = json.dumps(
            {
                "activeState": "failed",
                "released": False,
                "fenced": True,
                "sessionId": "boot-a",
                "observedAt": time.time(),
            }
        ).encode()
        coordinator = NodeDrainCoordinator(client, timeout=0.1, poll_interval=0.001)
        request = coordinator.begin("slave-a")
        coordinator.wait(request)
        coordinator.finish(request)
        assert "/hanix/v1/maintenance/nodes/slave-a" not in client.values

    def test_idle_legacy_node_requires_remote_inactive_check(self) -> None:
        """Allow first upgrade only when old units have no active links."""
        client = DrainClient()
        client.values.pop("/hanix/v1/installed/slave-a")
        fencer = FakeFencer()
        coordinator = NodeDrainCoordinator(client, fencer, timeout=0.1)
        request = coordinator.begin("slave-a", "192.0.2.11", "moss", ("web.service",))
        assert request.legacy_idle
        coordinator.wait(request)
        assert request.units == ("web.service",)
        coordinator.finish(request)

    def test_active_or_linked_legacy_unit_blocks_first_upgrade(self) -> None:
        """Fail closed when legacy systemd state cannot prove the unit idle."""
        client = DrainClient()
        client.values.pop("/hanix/v1/installed/slave-a")
        with pytest.raises(MaintenanceError, match="active or linked"):
            NodeDrainCoordinator(client, FakeFencer(False)).begin(
                "slave-a", "192.0.2.11", "moss", ("web.service",)
            )

    def test_stale_installed_manifest_uses_legacy_remote_proof(self) -> None:
        """Do not trust etcd installed data from a different active generation."""
        client = DrainClient()
        client.values["/hanix/v1/installed/slave-a"] = json.dumps(
            {
                "systemRevision": "new-system",
                "applications": [{"units": ["web.service"]}],
            }
        ).encode()
        fencer = FakeFencer()
        request = NodeDrainCoordinator(client, fencer, timeout=0.1).begin(
            "slave-a",
            "192.0.2.11",
            "moss",
            ("web.service",),
            active_system="/nix/store/" + "a" * 32 + "-old-system",
        )
        assert request.legacy_idle

    def test_legacy_owner_is_fenced_after_controller_revokes_it(self) -> None:
        """Publish matching release proof only after strict remote fencing."""
        client = DrainClient()
        client.values.pop("/hanix/v1/installed/slave-a")
        client.values["/hanix/v1/assignments/web"] = json.dumps(
            {
                "instance": "web",
                "node_id": "slave-a",
                "unit": "web.service",
                "session_id": "boot-a",
                "generation": 7,
            }
        ).encode()
        client.remove_assignment_after_release = True
        fencer = FakeFencer()
        coordinator = NodeDrainCoordinator(client, fencer, timeout=0.1)
        request = coordinator.begin("slave-a", "192.0.2.11", "moss", ("web.service",))
        client.values["/hanix/v1/assignments/web"] = json.dumps(
            {
                "instance": "web",
                "node_id": "slave-a",
                "unit": "web.service",
                "session_id": "boot-a",
                "generation": 7,
                "desiredState": "revoking",
            }
        ).encode()
        coordinator.wait(request)
        assert fencer.stopped == [("web.service",)]
        proof = json.loads(client.values["/hanix/v1/nodes/slave-a/apps/web"])
        assert proof["released"] is True
        assert proof["ownerSessionId"] == "boot-a"
        assert proof["generation"] == 7
        coordinator.finish(request)
        assert fencer.started == [("192.0.2.11", "moss")]

    def test_current_assignment_uses_agent_drain_during_generation_upgrade(self) -> None:
        """Keep the live agent running for fresh current-generation release proof."""
        client = DrainClient()
        active_system = "/nix/store/" + "a" * 32 + "-old-system"
        client.values["/hanix/v1/installed/slave-a"] = json.dumps(
            {
                "systemRevision": "a" * 32 + "-old-system",
                "applications": [{"units": ["web.service"]}],
            }
        ).encode()
        client.values["/hanix/v1/assignments/web"] = json.dumps(
            {
                "instance": "web",
                "node_id": "slave-a",
                "unit": "web.service",
                "session_id": "boot-a",
                "generation": 7,
                "desiredState": "revoking",
            }
        ).encode()
        client.remove_assignment_after_release = True
        fencer = FakeFencer()
        coordinator = NodeDrainCoordinator(client, fencer, timeout=0.1)
        request = coordinator.begin(
            "slave-a", "192.0.2.11", "moss", active_system=active_system
        )
        assert request.legacy_assignments == ()
        assert request.legacy_idle is False
        assert fencer.stopped == []
        coordinator.finish(request)

    def test_stale_durable_owner_is_fenced_when_assignment_is_gone(self) -> None:
        """Recover a revoked owner after an agent restart erased its assignment."""
        client = DrainClient()
        client.values.pop("/hanix/v1/installed/slave-a")
        client.values["/hanix/v1/owners/web"] = json.dumps(
            {
                "instance": "web",
                "node_id": "slave-a",
                "unit": "web.service",
                "session_id": "boot-a",
                "generation": 7,
                "desiredState": "revoking",
            }
        ).encode()
        fencer = FakeFencer()
        coordinator = NodeDrainCoordinator(client, fencer, timeout=0.1)
        request = coordinator.begin("slave-a", "192.0.2.11", "moss")
        coordinator.wait(request)
        proof = json.loads(client.values["/hanix/v1/nodes/slave-a/apps/web"])
        assert proof["ownerSessionId"] == "boot-a"
        assert proof["generation"] == 7
        assert fencer.stopped == [("web.service",)]
        coordinator.finish(request)


class TestRemoteNodeFencer:
    """Enforce strict SSH and inspect only systemd activation facts."""

    def test_stop_uses_verified_ssh_and_checks_agent_and_unit(self) -> None:
        """Stop a legacy app and agent only with explicit host verification."""
        runner = FencerRunner()
        fencer = RemoteNodeFencer(runner)
        assert fencer.stop_legacy("192.0.2.11", "moss", ("web.service",))
        assert len(runner.calls) == 4
        assert all("StrictHostKeyChecking=yes" in call for call in runner.calls)
        assert "systemctl stop web.service" in runner.calls[0][-1]
        assert "systemctl stop hanix-agent.service" in runner.calls[1][-1]

    def test_start_agent_uses_verified_ssh(self) -> None:
        """Restore the legacy agent through passwordless verified SSH."""
        runner = FencerRunner()
        RemoteNodeFencer(runner).start_agent("192.0.2.11", "moss")
        assert len(runner.calls) == 1
        assert "StrictHostKeyChecking=yes" in runner.calls[0]
        assert "systemctl start hanix-agent.service" in runner.calls[0][-1]

    def test_absent_unit_is_accepted_only_after_inactive_state_check(self) -> None:
        """Permit removed units only when fresh SSH inspection proves inactive."""
        runner = MissingUnitRunner()
        fencer = RemoteNodeFencer(runner)

        assert fencer.stop_legacy("192.0.2.11", "moss", ("web.service",))
        assert len(runner.calls) == 5
        assert all("StrictHostKeyChecking=yes" in call for call in runner.calls)

    def test_inactive_required_unit_is_safe_to_drain(self) -> None:
        """Allow stopped dependencies when their requiring target is inactive."""
        runner = LinkedUnitRunner("inactive")
        fencer = RemoteNodeFencer(runner)

        assert fencer.verify_inactive(
            "192.0.2.11", "moss", ("postgresql.service",)
        )
        assert any("postgresql.target" in call[-1] for call in runner.calls)

    def test_active_required_unit_blocks_drain(self) -> None:
        """Keep fencing closed while a related activation unit is active."""
        fencer = RemoteNodeFencer(LinkedUnitRunner("active"))

        assert not fencer.verify_inactive(
            "192.0.2.11", "moss", ("postgresql.service",)
        )
