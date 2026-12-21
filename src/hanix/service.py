"""Standalone deployment orchestration at the CLI boundary."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from hanix.deployment import (
    BuildRunner,
    RemoteActivationManager,
    RemoteActivationRequest,
    RemoteSourceRequest,
    RemoteSourceResolver,
    StageBuilder,
    StageRequest,
)
from hanix.maintenance import DrainRequest, NodeDrainCoordinator
from hanix.manifest import InstalledManifestReader, ManifestError
from hanix.operation import (
    DeploymentOperation,
    DeploymentStateMachine,
    OperationError,
    OperationStore,
)


@dataclass(frozen=True)
class DeploymentInputs:
    """Collect immutable source and target inputs for one deployment."""

    operation_id: str
    remote: str
    revision: str
    node: str
    previous_generation: str
    target: str
    gc_root: str
    user: str = "moss"
    timeout_seconds: int = 300


class DeploymentService:
    """Coordinate source resolution, staging, activation, and state updates."""

    def __init__(
        self,
        runner: BuildRunner,
        store: OperationStore,
        maintenance: NodeDrainCoordinator | None = None,
    ) -> None:
        """Compose command boundaries with the durable operation state machine."""
        self._runner = runner
        self._store = store
        self._operations = DeploymentStateMachine(store)
        self._maintenance = maintenance

    def apply(
        self, inputs: DeploymentInputs, approved: bool, timestamp: str
    ) -> DeploymentOperation:
        """Deploy one exact revision only after explicit operator approval."""
        if not approved:
            raise ValueError("deployment requires explicit approval")
        existing = self._store.get(inputs.operation_id)
        if existing is not None:
            expected = (
                existing.node,
                existing.target_revision,
                existing.previous_generation,
                existing.target,
                existing.user,
            )
            requested = (
                inputs.node,
                inputs.revision,
                inputs.previous_generation,
                inputs.target,
                inputs.user,
            )
            if expected != requested:
                raise OperationError(
                    "operation ID already names different deployment data"
                )
            if existing.state in {"succeeded", "failed", "cancelled"}:
                return existing
            raise OperationError(
                "deployment operation already started; query its status"
            )
        operation = self._operations.create(
            DeploymentOperation(
                inputs.operation_id,
                inputs.node,
                inputs.revision,
                None,
                inputs.previous_generation,
                timestamp,
                timestamp,
                "queued",
                target=inputs.target,
                user=inputs.user,
            )
        )
        drain: DrainRequest | None = None
        try:
            self._operations.transition(inputs.operation_id, "validating", self._now())
            RemoteSourceResolver(self._runner).resolve(
                RemoteSourceRequest(inputs.remote, inputs.revision, inputs.node)
            )
            self._operations.transition(inputs.operation_id, "building", self._now())
            staged = StageBuilder(self._runner).stage(
                StageRequest(
                    f"{inputs.remote}?rev={inputs.revision}#nixosConfigurations.{inputs.node}.config.system.build.toplevel",
                    inputs.gc_root,
                    inputs.timeout_seconds,
                )
            )
            operation = self._operations.transition(
                inputs.operation_id, "staged", self._now()
            )
            staged_operation = self._store.get(operation.operation_id)
            assert staged_operation is not None
            operation = replace(
                staged_operation,
                closure=staged.system_path,
                updated_at=self._now(),
            )
            self._store.save(operation)
            activation = RemoteActivationManager(self._runner)
            activation_request = RemoteActivationRequest(
                inputs.target,
                inputs.user,
                staged.system_path,
                inputs.previous_generation,
                True,
            )
            if (
                activation.current_system(activation_request)
                != inputs.previous_generation
            ):
                raise OperationError("target system changed after the deployment plan")
            if self._maintenance is not None:
                units = self._staged_units(staged.system_path, inputs.node)
                drain = self._maintenance.begin(
                    inputs.node,
                    inputs.target,
                    inputs.user,
                    units,
                    active_system=inputs.previous_generation,
                )
                self._maintenance.wait(drain)
            self._operations.transition(inputs.operation_id, "activating", self._now())
            activation.activate(activation_request)
            self._operations.transition(inputs.operation_id, "verifying", self._now())
            return self._operations.transition(
                inputs.operation_id, "succeeded", self._now()
            )
        except Exception as error:
            failed = self._store.get(inputs.operation_id)
            if failed is not None and failed.state == "activating":
                self._operations.transition(
                    inputs.operation_id, "interrupted", self._now(), str(error)
                )
            elif failed is not None and failed.state in {
                "validating",
                "building",
                "staged",
            }:
                self._operations.transition(
                    inputs.operation_id, "failed", self._now(), str(error)
                )
            raise
        finally:
            if drain is not None and self._maintenance is not None:
                self._maintenance.finish(drain)

    def _now(self) -> str:
        """Return a fresh UTC timestamp for a persisted state transition."""
        return datetime.now(UTC).isoformat()

    def _staged_units(self, system_path: str, hostname: str) -> tuple[str, ...]:
        """Read managed units directly from the immutable target generation."""
        directory = Path(system_path) / "etc/hanix"
        if not directory.exists():
            return ()
        try:
            manifest = InstalledManifestReader().read(directory, hostname, system_path)
        except ManifestError as error:
            raise OperationError("staged node manifest is invalid") from error
        units: set[str] = set()
        for application in manifest.applications:
            app_units = application.get("units")
            if not isinstance(app_units, list) or any(
                not isinstance(unit, str) for unit in app_units
            ):
                raise OperationError("staged app unit contract is invalid")
            units.update(cast(str, unit) for unit in app_units)
        return tuple(sorted(units))
