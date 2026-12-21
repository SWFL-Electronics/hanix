"""Integration tests for standalone deployment orchestration."""

from hanix.operation import DeploymentOperation
from hanix.service import DeploymentInputs, DeploymentService


class MemoryStore:
    """Store deployment records for one integration test."""

    def __init__(self) -> None:
        """Initialize records."""
        self.records: dict[str, DeploymentOperation] = {}

    def get(self, operation_id: str) -> DeploymentOperation | None:
        """Return one record."""
        return self.records.get(operation_id)

    def save(self, operation: DeploymentOperation) -> None:
        """Save one record."""
        self.records[operation.operation_id] = operation


class FakeDeploymentRunner:
    """Return deterministic metadata and staged systems without a checkout."""

    def __init__(self) -> None:
        """Initialize command capture."""
        self.calls: list[tuple[str, ...]] = []
        self.active = "/nix/store/" + "b" * 32 + "-old-system"

    def run(self, arguments: tuple[str, ...]) -> str:
        """Simulate Git, Nix metadata, build, retention, and activation."""
        self.calls.append(arguments)
        if arguments[0] == "git":
            return "a" * 40 + "\trefs/heads/main\n"
        if arguments[1] == "flake":
            return '{"locked":{"rev":"' + "a" * 40 + '"}}'
        if arguments[1] == "build":
            return "/nix/store/" + "a" * 32 + "-staged-system\n"
        if arguments[0] == "nix" and arguments[1] == "eval":
            return '{"schemaVersion":1,"nodes":[]}'
        if arguments[0] == "ssh" and arguments[-1].startswith("readlink"):
            return self.active
        if arguments[0] == "ssh" and "switch-to-configuration" in arguments[-1]:
            self.active = "/nix/store/" + "a" * 32 + "-staged-system"
        return ""


class FailingDeploymentRunner(FakeDeploymentRunner):
    """Fail during staging to verify generation-preserving error handling."""

    def run(self, arguments: tuple[str, ...]) -> str:
        """Raise a bounded build error at the staging boundary."""
        if arguments[1] == "build":
            raise RuntimeError("synthetic build failure")
        return super().run(arguments)


class RecordingMaintenance:
    """Record the drain boundary relative to remote generation preflight."""

    def __init__(self, runner: FakeDeploymentRunner) -> None:
        """Store the command trace inspected when the drain begins."""
        self.runner = runner
        self.events: list[str] = []
        self.fail_drain = False

    def begin(
        self,
        node_id: str,
        target: str,
        user: str,
        units: tuple[str, ...],
        active_system: str | None = None,
    ):
        """Begin only after strict SSH has read the current generation."""
        assert active_system is not None
        assert any(
            call[-1] == "readlink -f /run/current-system" for call in self.runner.calls
        )
        assert not any(
            "switch-to-configuration" in call[-1] for call in self.runner.calls
        )
        self.events.append(f"begin:{node_id}:{target}:{user}:{','.join(units)}")
        return object()

    def wait(self, request) -> None:
        """Record that release proof completed before activation."""
        self.events.append("wait")
        if self.fail_drain:
            raise RuntimeError("installed node manifest is unavailable")

    def finish(self, request) -> None:
        """Record the completed maintenance lifecycle."""
        self.events.append("finish")


class TestDeploymentService:
    """Check two approved revisions can be staged and activated independently."""

    def test_two_revisions_and_rollback_state(self) -> None:
        """Preserve the prior generation for each successive deployment."""
        runner = FakeDeploymentRunner()
        store = MemoryStore()
        service = DeploymentService(runner, store)
        first = service.apply(
            DeploymentInputs(
                "op-1",
                "https://example/fleet.git",
                "a" * 40,
                "node-a",
                "/nix/store/" + "b" * 32 + "-old-system",
                "node-a",
                "/run/hanix/op-1",
            ),
            True,
            "t1",
        )
        second = service.apply(
            DeploymentInputs(
                "op-2",
                "https://example/fleet.git",
                "b" * 40,
                "node-a",
                first.closure or "/nix/store/" + "b" * 32 + "-old-system",
                "node-a",
                "/run/hanix/op-2",
            ),
            True,
            "t2",
        )
        assert first.state == "succeeded"
        assert second.previous_generation == "/nix/store/" + "a" * 32 + "-staged-system"
        assert not any(
            "checkout" in argument for call in runner.calls for argument in call
        )

    def test_failed_build_records_failure_without_activation(self) -> None:
        """Record a failed build while retaining the prior generation."""
        store = MemoryStore()
        service = DeploymentService(FailingDeploymentRunner(), store)
        try:
            service.apply(
                DeploymentInputs(
                    "op-fail",
                    "https://example/fleet.git",
                    "a" * 40,
                    "node-a",
                    "/nix/store/" + "b" * 32 + "-old-system",
                    "node-a",
                    "/run/hanix/op-fail",
                ),
                True,
                "t1",
            )
        except RuntimeError:
            pass
        else:
            raise AssertionError("the synthetic build must fail")
        operation = store.get("op-fail")
        assert operation is not None
        assert operation.state == "failed"
        assert operation.previous_generation == "/nix/store/" + "b" * 32 + "-old-system"
        assert operation.closure is None

    def test_preflights_before_drain_and_activates_after_release(self) -> None:
        """Verify SSH identity and generation before excluding a node."""
        runner = FakeDeploymentRunner()
        maintenance = RecordingMaintenance(runner)
        service = DeploymentService(runner, MemoryStore(), maintenance)  # type: ignore[arg-type]
        result = service.apply(
            DeploymentInputs(
                "op-drain",
                "https://example/fleet.git",
                "a" * 40,
                "node-a",
                "/nix/store/" + "b" * 32 + "-old-system",
                "node-a",
                "/run/hanix/op-drain",
            ),
            True,
            "t1",
        )
        assert result.state == "succeeded"
        assert maintenance.events == ["begin:node-a:node-a:moss:", "wait", "finish"]

    def test_failed_drain_records_failure_without_activation(self) -> None:
        """Persist a release-proof failure and keep the prior generation."""
        runner = FakeDeploymentRunner()
        maintenance = RecordingMaintenance(runner)
        maintenance.fail_drain = True
        store = MemoryStore()
        service = DeploymentService(runner, store, maintenance)  # type: ignore[arg-type]
        try:
            service.apply(
                DeploymentInputs(
                    "op-drain-fail",
                    "https://example/fleet.git",
                    "a" * 40,
                    "node-a",
                    "/nix/store/" + "b" * 32 + "-old-system",
                    "node-a",
                    "/run/hanix/op-drain-fail",
                ),
                True,
                "t1",
            )
        except RuntimeError:
            pass
        else:
            raise AssertionError("the missing release proof must block activation")
        operation = store.get("op-drain-fail")
        assert operation is not None
        assert operation.state == "failed"
        assert operation.error == "installed node manifest is unavailable"
        assert not any("switch-to-configuration" in call[-1] for call in runner.calls)
        assert maintenance.events == ["begin:node-a:node-a:moss:", "wait", "finish"]
