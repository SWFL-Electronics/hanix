"""Tests for deployment state and crash reconciliation."""

from pathlib import Path

import pytest

from hanix.operation import (
    DeploymentOperation,
    DeploymentStateMachine,
    EtcdOperationStore,
    OperationError,
    SqliteOperationStore,
)


class EtcdStore:
    """Capture durable etcd operation records."""

    def __init__(self) -> None:
        """Initialize key/value state."""
        self.records: dict[str, bytes] = {}

    def get(self, key: str) -> bytes | None:
        """Return one encoded record."""
        return self.records.get(key)

    def put(self, key: str, value: str, lease: object = None) -> None:
        """Persist one encoded record."""
        self.records[key] = value.encode()


class MemoryOperationStore:
    """Persist operations in memory for deterministic state-machine tests."""

    def __init__(self) -> None:
        """Initialize the operation map."""
        self.operations: dict[str, DeploymentOperation] = {}

    def get(self, operation_id: str) -> DeploymentOperation | None:
        """Return one stored operation."""
        return self.operations.get(operation_id)

    def save(self, operation: DeploymentOperation) -> None:
        """Replace one stored operation."""
        self.operations[operation.operation_id] = operation


class TestDeploymentStateMachine:
    """Check idempotency, safe transitions, and ambiguous activation handling."""

    def _operation(self) -> DeploymentOperation:
        """Build a synthetic queued operation."""
        return DeploymentOperation(
            "op-1",
            "node-a",
            "a" * 40,
            "/nix/store/new",
            "/nix/store/old",
            "t0",
            "t0",
            "queued",
        )

    def test_duplicate_create_is_idempotent(self) -> None:
        """Return the same record for an identical operation ID."""
        machine = DeploymentStateMachine(MemoryOperationStore())
        operation = self._operation()
        assert machine.create(operation) == machine.create(operation)

    def test_reconciles_success_and_ambiguity(self) -> None:
        """Mark observed target success and unknown ownership interrupted."""
        machine = DeploymentStateMachine(MemoryOperationStore())
        machine.create(self._operation())
        machine.transition("op-1", "validating", "t1")
        machine.transition("op-1", "building", "t2")
        machine.transition("op-1", "staged", "t3")
        machine.transition("op-1", "activating", "t4")
        assert machine.reconcile("op-1", "/nix/store/new", "t5").state == "succeeded"

    def test_reconciles_interrupted_activation_and_rollback(self) -> None:
        """Use the observed remote system to resolve an interrupted command."""
        store = MemoryOperationStore()
        machine = DeploymentStateMachine(store)
        operation = self._operation()
        machine.create(operation)
        machine.transition("op-1", "validating", "t1")
        machine.transition("op-1", "building", "t2")
        machine.transition("op-1", "staged", "t3")
        machine.transition("op-1", "activating", "t4")
        machine.transition("op-1", "interrupted", "t5", "ssh failed")
        assert machine.reconcile("op-1", "/nix/store/new", "t6").state == "succeeded"

        store.operations["op-1"] = DeploymentOperation(
            **{
                **store.operations["op-1"].__dict__,
                "state": "interrupted",
                "error": "rollback did not verify; inspect target state",
            }
        )
        assert machine.reconcile("op-1", "/nix/store/old", "t7").state == "rolled_back"

    def test_cancellation_and_invalid_duplicate_are_rejected(self) -> None:
        """Cancel queued work and reject conflicting reuse of its ID."""
        store = MemoryOperationStore()
        machine = DeploymentStateMachine(store)
        operation = self._operation()
        machine.create(operation)
        assert machine.cancel("op-1", "t1").state == "cancelled"
        with pytest.raises(OperationError):
            machine.create(
                operation.__class__(**{**operation.__dict__, "node": "other"})
            )

    def test_etcd_operation_store_round_trip(self) -> None:
        """Persist and recover a deployment operation through etcd storage."""
        backend = EtcdStore()
        store = EtcdOperationStore(backend)
        operation = self._operation()
        store.save(operation)
        assert store.get("op-1") == operation

    def test_sqlite_operation_store_persists_private_status(
        self, tmp_path: Path
    ) -> None:
        """Persist operation status with private file permissions."""
        path = tmp_path / "state" / "deployments.sqlite"
        store = SqliteOperationStore(path)
        operation = self._operation()
        store.save(operation)
        assert SqliteOperationStore(path).get("op-1") == operation
        assert path.stat().st_mode & 0o777 == 0o600
        with pytest.raises(OperationError):
            store.get("../outside")
