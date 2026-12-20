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
