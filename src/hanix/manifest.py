"""Desired and installed application manifest boundaries."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast


class ManifestError(ValueError):
    """Identify invalid manifest versions or secret-bearing metadata."""


@dataclass(frozen=True)
class ApplicationManifest:
    """Describe one non-secret desired or installed application instance."""

    instance_id: str
    app_id: str
    version: str
    spec_digest: str
    required_units: tuple[str, ...]
    eligible_nodes: tuple[str, ...]

    def validate(self) -> None:
        """Reject incomplete identity or empty effective specification metadata."""
        if not all((self.instance_id, self.app_id, self.version, self.spec_digest)):
            raise ManifestError("application manifest identity and digest are required")
        if any(
            "secret" in unit.lower() or "token" in unit.lower()
            for unit in self.required_units
        ):
            raise ManifestError("application manifest must not contain secrets")


@dataclass(frozen=True)
class FleetManifest:
    """Expose desired applications and their node eligibility."""

    revision: str
    applications: tuple[ApplicationManifest, ...]

    def validate(self) -> None:
        """Validate each desired application manifest."""
        if not self.revision:
            raise ManifestError("fleet revision is required")
        for application in self.applications:
            application.validate()


class InstalledManifest:
    """Compare locally installed application specs with desired state."""

    def __init__(self, applications: tuple[ApplicationManifest, ...]) -> None:
        """Index validated locally installed applications by instance ID."""
        for application in applications:
            application.validate()
        self._applications = {
            application.instance_id: application for application in applications
        }

    def compatible(self, desired: ApplicationManifest) -> bool:
        """Return true only when installed digest and version match desired state."""
        installed = self._applications.get(desired.instance_id)
        return installed is not None and (
            installed.version == desired.version
            and installed.spec_digest == desired.spec_digest
        )


@dataclass(frozen=True)
class NodeInstalledManifest:
    """Describe the application contract installed in one system generation."""

    hostname: str
    fleet_revision: str
    system_revision: str
    applications: tuple[dict[str, object], ...]

    def serialize(self) -> str:
        """Encode the validated local contract for etcd observation."""
        return json.dumps(
            {
                "schemaVersion": 1,
                "hostname": self.hostname,
                "fleetRevision": self.fleet_revision,
                "systemRevision": self.system_revision,
                "applications": self.applications,
            },
            sort_keys=True,
        )


class InstalledManifestReader:
    """Read the non-secret contract embedded in the active NixOS generation."""

    def read(
        self, directory: Path, hostname: str, system_revision: str
    ) -> NodeInstalledManifest:
        """Load and validate the current revision and all generated app specs."""
        try:
            revision = (
                (directory / "fleet-revision").read_text(encoding="utf-8").strip()
            )
        except OSError as error:
            raise ManifestError("installed fleet revision is unavailable") from error
        if not revision or not system_revision:
            raise ManifestError("installed system identity is incomplete")
        if len(revision) != 40 or any(
            character not in "0123456789abcdef" for character in revision
        ):
            raise ManifestError("installed fleet revision is not immutable")
        application_directory = directory / "apps"
        paths = sorted(application_directory.glob("*.json"))
        applications: list[dict[str, object]] = []
        identifiers: set[str] = set()
        for path in paths:
            try:
                decoded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, TypeError) as error:
                raise ManifestError("installed app contract is invalid") from error
            if not isinstance(decoded, dict):
                raise ManifestError("installed app contract is invalid")
            record = cast(dict[str, object], decoded)
            self._validate_application(record, path.stem)
            instance_id = cast(str, record["instanceId"])
            if instance_id in identifiers:
                raise ManifestError("installed app instance is duplicated")
            identifiers.add(instance_id)
            applications.append(record)
        return NodeInstalledManifest(
            hostname, revision, system_revision, tuple(applications)
        )

    def _validate_application(
        self, record: dict[str, object], filename_id: str
    ) -> None:
        """Reject incomplete, mismatched, or secret-bearing app contracts."""
        required = ("instanceId", "appId", "version", "specDigest", "units")
        if record.get("schemaVersion") != 1:
            raise ManifestError("installed app identity or spec is incomplete")
        if self._contains_secret_key(record):
            raise ManifestError("installed app contract must not contain secrets")
        if any(not record.get(key) for key in required):
            raise ManifestError("installed app identity or spec is incomplete")
        digest = record["specDigest"]
        if (
            not isinstance(record["instanceId"], str)
            or not isinstance(record["appId"], str)
            or not isinstance(record["version"], str)
            or record["instanceId"] != filename_id
            or not isinstance(record["units"], list)
            or any(not isinstance(unit, str) for unit in record["units"])
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
        ):
            raise ManifestError("installed app identity does not match its file")
        spec = {key: value for key, value in record.items() if key != "specDigest"}
        digest = hashlib.sha256(
            json.dumps(
                spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        ).hexdigest()
        if record["specDigest"] != digest:
            raise ManifestError("installed app spec digest does not match its metadata")

    def _contains_secret_key(self, value: object) -> bool:
        """Detect secret-like key names recursively without inspecting values."""
        if isinstance(value, dict):
            return any(
                any(
                    word in str(key).lower()
                    for word in ("secret", "token", "password", "credential")
                )
                or self._contains_secret_key(item)
                for key, item in value.items()
            )
        if isinstance(value, list):
            return any(self._contains_secret_key(item) for item in value)
        return False


class ManifestWriter(Protocol):
    """Accept a durable manifest record."""

    def put(self, key: str, value: str) -> None:
        """Store one serialized manifest value."""


class DesiredManifestPublisher:
    """Publish one generation-matched desired manifest to etcd."""

    def __init__(self, client: ManifestWriter) -> None:
        """Store the authorized desired-state writer."""
        self._client = client

    def publish(self, directory: Path) -> str:
        """Validate and write the immutable revision and active manifest keys."""
        try:
            decoded = json.loads(
                (directory / "desired-manifest.json").read_text(encoding="utf-8")
            )
            generation_revision = (
                (directory / "fleet-revision").read_text(encoding="utf-8").strip()
            )
        except (OSError, json.JSONDecodeError, TypeError) as error:
            raise ManifestError("accepted fleet manifest is unavailable") from error
        if not isinstance(decoded, dict):
            raise ManifestError("accepted fleet manifest is invalid")
        manifest = cast(dict[str, object], decoded)
        revision = manifest.get("revision")
        if (
            manifest.get("schemaVersion") != 1
            or not isinstance(revision, str)
            or len(revision) != 40
            or any(character not in "0123456789abcdef" for character in revision)
            or revision != generation_revision
            or not isinstance(manifest.get("nodes"), list)
            or not isinstance(manifest.get("applications"), list)
        ):
            raise ManifestError(
                "accepted fleet manifest does not match this generation"
            )
        payload = json.dumps(manifest, sort_keys=True)
        self._client.put(f"/hanix/v1/manifest/{revision}", payload)
        self._client.put("/hanix/v1/manifest/current", payload)
        return revision
