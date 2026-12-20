"""Deployment operation state and crash reconciliation."""

import json
import re
import sqlite3
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

DeploymentState = Literal[
    "queued",
    "validating",
    "building",
    "staged",
    "activating",
    "verifying",
    "succeeded",
    "failed",
    "cancelled",
    "rolled_back",
    "interrupted",
]


class OperationError(RuntimeError):
    """Identify an invalid or conflicting deployment operation."""


class OperationStore(Protocol):
    """Persist deployment records at the operation boundary."""

    def get(self, operation_id: str) -> "DeploymentOperation | None":
        """Return one operation by ID."""

    def save(self, operation: "DeploymentOperation") -> None:
        """Persist one operation record."""


@dataclass(frozen=True)
class DeploymentOperation:
    """Record durable deployment state and recovery facts."""

    operation_id: str
    node: str
    target_revision: str
    closure: str | None
    previous_generation: str | None
    created_at: str
    updated_at: str
    state: DeploymentState
    error: str | None = None
    target: str | None = None
    user: str = "moss"


class DeploymentStateMachine:
    """Create idempotent operations and enforce safe state transitions."""

    _transitions: dict[DeploymentState, frozenset[DeploymentState]] = {
        "queued": frozenset({"validating", "cancelled", "interrupted"}),
        "validating": frozenset({"building", "failed", "cancelled", "interrupted"}),
        "building": frozenset({"staged", "failed", "cancelled", "interrupted"}),
        "staged": frozenset({"activating", "failed", "cancelled", "interrupted"}),
        "activating": frozenset({"verifying", "failed", "interrupted"}),
        "verifying": frozenset({"succeeded", "failed", "interrupted"}),
        "succeeded": frozenset({"rolled_back", "interrupted"}),
        "rolled_back": frozenset(),
        "failed": frozenset(),
        "cancelled": frozenset(),
        "interrupted": frozenset({"succeeded", "failed", "rolled_back"}),
    }

    def __init__(self, store: OperationStore) -> None:
        """Store the injected durable operation store."""
        self._store = store

    def create(self, operation: DeploymentOperation) -> DeploymentOperation:
        """Create an operation or return the identical existing operation."""
        existing = self._store.get(operation.operation_id)
        if existing is not None:
            if existing != operation:
                raise OperationError(
                    "operation ID already names different deployment data"
                )
            return existing
        self._store.save(operation)
        return operation

    def transition(
        self,
        operation_id: str,
        state: DeploymentState,
        timestamp: str,
        error: str | None = None,
    ) -> DeploymentOperation:
        """Persist one allowed transition with its timestamp and error."""
        operation = self._require(operation_id)
        if state not in self._transitions[operation.state]:
            raise OperationError(f"invalid transition {operation.state} -> {state}")
        updated = replace(operation, state=state, updated_at=timestamp, error=error)
        self._store.save(updated)
        return updated

    def cancel(self, operation_id: str, timestamp: str) -> DeploymentOperation:
        """Cancel only an operation that has not begun activation."""
        operation = self._require(operation_id)
        if "cancelled" not in self._transitions[operation.state]:
            raise OperationError("active deployment cannot be cancelled safely")
        return self.transition(operation_id, "cancelled", timestamp)

    def reconcile(
        self, operation_id: str, actual_generation: str | None, timestamp: str
    ) -> DeploymentOperation:
        """Resolve activation ambiguity from the observed active generation."""
        operation = self._require(operation_id)
        if operation.state not in {"activating", "verifying", "interrupted"}:
            return operation
        if actual_generation == operation.closure:
            if operation.state == "interrupted":
                return self.transition(operation_id, "succeeded", timestamp)
            if operation.state == "activating":
                self.transition(operation_id, "verifying", timestamp)
            return self.transition(operation_id, "succeeded", timestamp)
        if actual_generation == operation.previous_generation:
            if operation.state == "interrupted" and operation.error:
                if operation.error.startswith("rollback did not verify"):
                    return self.transition(operation_id, "rolled_back", timestamp)
                return self.transition(
                    operation_id,
                    "failed",
                    timestamp,
                    "activation did not change generation",
                )
            return self.transition(
                operation_id,
                "failed",
                timestamp,
                "activation did not change generation",
            )
        return self.transition(
            operation_id, "interrupted", timestamp, "actual generation is ambiguous"
        )

    def _require(self, operation_id: str) -> DeploymentOperation:
        """Load an operation or reject an unknown ID."""
        operation = self._store.get(operation_id)
        if operation is None:
            raise OperationError("unknown deployment operation")
        return operation


class EtcdOperationStore:
    """Persist deployment operations under the versioned etcd job prefix."""

    def __init__(self, client: "OperationClient") -> None:
        """Store the injected etcd client boundary."""
        self._client = client

    def get(self, operation_id: str) -> DeploymentOperation | None:
        """Load one durable operation from etcd."""
        raw = self._client.get(f"/hanix/v1/deploy-jobs/{operation_id}")
        if raw is None:
            return None
        value = json.loads(raw)
        return DeploymentOperation(**value)

    def save(self, operation: DeploymentOperation) -> None:
        """Persist one complete operation record before returning to callers."""
        self._client.put(
            f"/hanix/v1/deploy-jobs/{operation.operation_id}",
            json.dumps(asdict(operation), sort_keys=True),
        )


class SqliteOperationStore:
    """Persist operator deployment status in a private local SQLite database."""

    _operation_id = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

    def __init__(self, path: Path) -> None:
        """Create the private state directory and operation table."""
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        self._path = path
        with sqlite3.connect(self._path) as database:
            database.execute(
                "CREATE TABLE IF NOT EXISTS operations "
                "(operation_id TEXT PRIMARY KEY, record TEXT NOT NULL)"
            )
        self._path.chmod(0o600)

    def get(self, operation_id: str) -> DeploymentOperation | None:
        """Return one saved operation by its stable identifier."""
        self._validate(operation_id)
        with sqlite3.connect(self._path) as database:
            row = database.execute(
                "SELECT record FROM operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return DeploymentOperation(**json.loads(row[0])) if row else None

    def save(self, operation: DeploymentOperation) -> None:
        """Atomically insert or replace one complete operation record."""
        self._validate(operation.operation_id)
        record = json.dumps(asdict(operation), sort_keys=True)
        with sqlite3.connect(self._path) as database:
            database.execute(
                "INSERT INTO operations VALUES (?, ?) "
                "ON CONFLICT(operation_id) DO UPDATE SET record = excluded.record",
                (operation.operation_id, record),
            )

    def _validate(self, operation_id: str) -> None:
        """Reject IDs that cannot safely identify a durable operation."""
        if not self._operation_id.fullmatch(operation_id):
            raise OperationError("invalid deployment operation ID")


class OperationClient(Protocol):
    """Define the small etcd surface needed by operation persistence."""

    def get(self, key: str) -> bytes | None:
        """Read a durable operation record."""

    def put(self, key: str, value: str, lease: object = None) -> None:
        """Write a durable operation record."""
