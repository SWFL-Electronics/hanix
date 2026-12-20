"""Immutable remote target-system prebuild boundaries."""

import json
import re
from dataclasses import dataclass
from typing import Protocol, cast


class PrebuildError(RuntimeError):
    """Identify a target build that cannot be safely staged."""


class BuildRunner(Protocol):
    """Define the external Nix command boundary for prebuilds."""

    def run(self, arguments: tuple[str, ...]) -> str:
        """Run a bounded Nix command and return standard output."""


@dataclass(frozen=True)
class PrebuildRequest:
    """Describe one immutable remote system build."""

    fleet_remote: str
    fleet_revision: str
    hostname: str


@dataclass(frozen=True)
class PrebuildResult:
    """Record the staged system path and authoritative closure identity."""

    flake_reference: str
    system_path: str
    closure_identity: str


class RemotePrebuilder:
    """Build exact remote fleet systems without retaining a fleet checkout."""

    _revision = re.compile(r"^[0-9a-fA-F]{40}$")
    _hostname = re.compile(r"^[a-z][a-z0-9-]*[a-z0-9]$|^[a-z]$")

    def __init__(self, runner: BuildRunner) -> None:
        """Store the injected Nix command runner."""
        self._runner = runner

    def build(self, request: PrebuildRequest) -> PrebuildResult:
        """Build and inspect one revision-pinned target system closure."""
        self._validate(request)
        reference = (
            f"{request.fleet_remote}?rev={request.fleet_revision}"
            f"#nixosConfigurations.{request.hostname}.config.system.build.toplevel"
        )
        output = self._runner.run(
            (
                "nix",
                "build",
                "--no-link",
                "--print-out-paths",
                "--no-write-lock-file",
                "--no-update-lock-file",
                reference,
            )
        )
        system_path = next((line for line in output.splitlines() if line), "")
        if not system_path.startswith("/nix/store/"):
            raise PrebuildError("Nix did not return a store system path")
        path_info = self._runner.run(("nix", "path-info", "--json", system_path))
        closure_identity = self._closure_identity(path_info)
        return PrebuildResult(reference, system_path, closure_identity)

    def _validate(self, request: PrebuildRequest) -> None:
        """Reject mutable revisions, local sources, and unsafe target names."""
        if not request.fleet_remote.startswith(("https://", "ssh://")):
            raise PrebuildError(
                "prebuild requires an external HTTPS or SSH fleet source"
            )
        if not self._revision.fullmatch(request.fleet_revision):
            raise PrebuildError("prebuild requires a full immutable revision")
        if not self._hostname.fullmatch(request.hostname):
            raise PrebuildError(
                "target hostname is not a safe configuration identifier"
            )

    def _closure_identity(self, output: str) -> str:
        """Extract a stable NAR hash or store path identity from path-info JSON."""
        try:
            records = cast(list[dict[str, object]], json.loads(output))
        except (json.JSONDecodeError, TypeError) as error:
            raise PrebuildError("Nix path-info returned invalid JSON") from error
        if not records:
            raise PrebuildError("Nix path-info returned no closure record")
        identity = records[0].get("narHash") or records[0].get("path")
        if not isinstance(identity, str) or not identity:
            raise PrebuildError("Nix path-info lacks a closure identity")
        return identity


@dataclass(frozen=True)
class RemoteSourceRequest:
    """Describe an immutable fleet source and evaluated node output."""

    remote: str
    revision: str
    hostname: str
    credential_path: str | None = None


@dataclass(frozen=True)
class RemoteSourceResult:
    """Record the fetch reference and metadata without retaining a checkout."""

    flake_reference: str
    metadata: str


class RemoteSourceResolver:
    """Fetch and validate a revision-pinned fleet source through Nix."""

    _revision = re.compile(r"^[0-9a-fA-F]{40}$")
    _hostname = re.compile(r"^[a-z][a-z0-9-]*[a-z0-9]$|^[a-z]$")

    def __init__(self, runner: BuildRunner) -> None:
        """Store the injected Nix command runner."""
        self._runner = runner

    def resolve(self, request: RemoteSourceRequest) -> RemoteSourceResult:
        """Fetch source metadata without creating a persistent fleet checkout."""
        self._validate(request)
        reference = (
            f"{request.remote}?rev={request.revision}"
            f"#nixosConfigurations.{request.hostname}"
        )
        metadata = self._runner.run(
            (
                "nix",
                "flake",
                "metadata",
                "--json",
                "--no-write-lock-file",
                reference,
            )
        )
        if not metadata.strip():
            raise PrebuildError("remote source returned no metadata")
        return RemoteSourceResult(reference, metadata)

    def _validate(self, request: RemoteSourceRequest) -> None:
        """Reject mutable, local, malformed, or store-based source credentials."""
        if not request.remote.startswith(("https://", "ssh://", "github:")):
            raise PrebuildError("remote source must be HTTPS, SSH, or GitHub shorthand")
        if "\n" in request.remote or "\n" in request.hostname:
            raise PrebuildError("remote source contains an invalid line break")
        if not self._revision.fullmatch(request.revision):
            raise PrebuildError("remote source requires a full immutable revision")
        if not self._hostname.fullmatch(request.hostname):
            raise PrebuildError("remote source requires a safe node output name")
        if request.credential_path and not request.credential_path.startswith("/run/"):
            raise PrebuildError("source credentials must remain outside the Nix store")


class RevisionError(RuntimeError):
    """Identify a source revision that cannot be trusted for deployment."""


@dataclass(frozen=True)
class RevisionRequest:
    """Describe an authoring-time ref resolution request."""

    remote: str
    ref: str


@dataclass(frozen=True)
class RevisionResult:
    """Record the immutable commit and manifest evaluated from it."""

    remote: str
    ref: str
    revision: str
    manifest: dict[str, object]


class RevisionResolver:
    """Resolve an approved ref once and evaluate its pinned manifest."""

    _revision = re.compile(r"^[0-9a-fA-F]{40}$")
    _ref = re.compile(r"^(refs/heads|refs/tags)/[A-Za-z0-9._/-]+$")

    def __init__(self, runner: BuildRunner) -> None:
        """Store the injected Git and Nix command runner."""
        self._runner = runner

    def resolve(self, request: RevisionRequest) -> RevisionResult:
        """Resolve one allowed ref and evaluate only its immutable revision."""
        self._validate(request)
        output = self._runner.run(("git", "ls-remote", request.remote, request.ref))
        revision = self._parse_revision(output)
        reference = f"{request.remote}?rev={revision}#hanixManifest"
        manifest_output = self._runner.run(
            ("nix", "eval", "--json", "--no-write-lock-file", reference)
        )
        manifest = self._parse_manifest(manifest_output, revision)
        return RevisionResult(request.remote, request.ref, revision, manifest)

    def _validate(self, request: RevisionRequest) -> None:
        """Reject local remotes and arbitrary webhook-controlled references."""
        if not request.remote.startswith(("https://", "ssh://", "github:")):
            raise RevisionError("revision source must be an approved remote")
        if not self._ref.fullmatch(request.ref):
            raise RevisionError("revision ref must be an explicit heads or tags ref")

    def _parse_revision(self, output: str) -> str:
        """Extract exactly one full commit from Git output."""
        records = [line.split()[0] for line in output.splitlines() if line.split()]
        if len(records) != 1 or not self._revision.fullmatch(records[0]):
            raise RevisionError("remote ref did not resolve to one full commit")
        return records[0]

    def _parse_manifest(self, output: str, revision: str) -> dict[str, object]:
        """Validate the non-secret manifest JSON shape."""
        try:
            manifest = cast(dict[str, object], json.loads(output))
        except (json.JSONDecodeError, TypeError) as error:
            raise RevisionError(
                "pinned source returned invalid manifest JSON"
            ) from error
        if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 1:
            raise RevisionError("pinned source returned an unsupported manifest")
        if manifest.get("revision") != revision:
            raise RevisionError(
                "pinned source manifest revision does not match its commit"
            )
        applications = manifest.get("applications")
        if not isinstance(manifest.get("nodes"), list) or not isinstance(
            applications, list
        ):
            raise RevisionError("pinned source manifest lacks nodes or applications")
        for application in applications:
            if (
                not isinstance(application, dict)
                or not isinstance(application.get("instanceId"), str)
                or not isinstance(application.get("specDigest"), str)
                or not isinstance(application.get("eligibleNodes"), list)
            ):
                raise RevisionError(
                    "pinned source manifest contains an invalid app spec"
                )
        return manifest


@dataclass(frozen=True)
class StageRequest:
    """Describe one bounded, revision-pinned system build."""

    flake_reference: str
    gc_root: str
    timeout_seconds: int


@dataclass(frozen=True)
class StageResult:
    """Record a staged system path and its retained GC root."""

    system_path: str
    gc_root: str
    status: str


class StageBuilder:
    """Build a system without switching and retain its closure for activation."""

    def __init__(self, runner: BuildRunner) -> None:
        """Store the injected bounded command runner."""
        self._runner = runner

    def stage(self, request: StageRequest) -> StageResult:
        """Run a bounded build and retain the resulting store path."""
        self._validate(request)
        output = self._runner.run(
            (
                "nix",
                "build",
                "--no-link",
                "--print-out-paths",
                "--no-write-lock-file",
                "--timeout",
                str(request.timeout_seconds),
                request.flake_reference,
            )
        )
        system_path = next((line for line in output.splitlines() if line), "")
        if not system_path.startswith("/nix/store/"):
            raise PrebuildError("stage build did not return a store path")
        self._runner.run(
            (
                "nix-store",
                "--add-root",
                request.gc_root,
                "--indirect",
                "--realise",
                system_path,
            )
        )
        return StageResult(system_path, request.gc_root, "staged")

    def _validate(self, request: StageRequest) -> None:
        """Reject mutable references, unsafe roots, and unbounded durations."""
        if "?rev=" not in request.flake_reference:
            raise PrebuildError("stage build requires a revision-pinned reference")
        if not request.gc_root.startswith("/run/hanix/"):
            raise PrebuildError("stage GC root must be in the runtime directory")
        if request.timeout_seconds < 1 or request.timeout_seconds > 3600:
            raise PrebuildError(
                "stage timeout must be bounded between 1 and 3600 seconds"
            )


@dataclass(frozen=True)
class ActivationRequest:
    """Describe an authorized activation of a retained system closure."""

    staged_system: str
    previous_system: str
    authorized: bool


@dataclass(frozen=True)
class ActivationResult:
    """Record the active and rollback system paths."""

    active_system: str
    rollback_system: str


class ActivationManager:
    """Activate one exact staged system and preserve its known-good predecessor."""

    def __init__(self, runner: BuildRunner) -> None:
        """Store the injected activation command runner."""
        self._runner = runner

    def activate(self, request: ActivationRequest) -> ActivationResult:
        """Switch to the staged closure only after explicit authorization."""
        self._validate(request)
        self._runner.run(
            (f"{request.staged_system}/bin/switch-to-configuration", "switch")
        )
        return ActivationResult(request.staged_system, request.previous_system)

    def rollback(self, system_path: str) -> None:
        """Switch back to the retained known-good system closure."""
        if not system_path.startswith("/nix/store/"):
            raise PrebuildError("rollback requires a retained Nix store system")
        self._runner.run((f"{system_path}/bin/switch-to-configuration", "switch"))

    def _validate(self, request: ActivationRequest) -> None:
        """Reject unauthorized or non-store activation paths."""
        if not request.authorized:
            raise PrebuildError("activation requires explicit authorization")
        if not request.staged_system.startswith("/nix/store/"):
            raise PrebuildError("activation requires a staged Nix store system")
        if not request.previous_system.startswith("/nix/store/"):
            raise PrebuildError("activation requires a retained previous system")
