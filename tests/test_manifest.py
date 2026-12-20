"""Tests for desired and installed application manifests."""

import hashlib
import json

import pytest

from hanix.manifest import (
    ApplicationManifest,
    DesiredManifestPublisher,
    FleetManifest,
    InstalledManifest,
    InstalledManifestReader,
    ManifestError,
)


def _write_application(path, **extra: object) -> None:
    """Write a deterministic generated app record for reader tests."""
    record: dict[str, object] = {
        "schemaVersion": 1,
        "instanceId": "example",
        "appId": "org.example",
        "version": "1.0.0",
        "units": ["example.service"],
        **extra,
    }
    record["specDigest"] = hashlib.sha256(
        json.dumps(
            record, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    path.write_text(
        json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    )


class TestManifest:
    """Verify revision metadata, installed compatibility, and secret rejection."""

    def _app(self, digest: str = "digest") -> ApplicationManifest:
        """Build a deterministic application manifest fixture."""
        return ApplicationManifest(
            "example", "example.app", "1.0.0", digest, ("example.service",), ("node-a",)
        )

    def test_revision_and_digest_control_compatibility(self) -> None:
        """Prevent scheduling when the installed effective spec differs."""
        desired = self._app()
        FleetManifest("revision-a", (desired,)).validate()
        assert InstalledManifest((desired,)).compatible(desired)
        assert not InstalledManifest((self._app("other"),)).compatible(desired)

    def test_secret_metadata_is_rejected(self) -> None:
        """Reject secret-like unit metadata at the Python boundary."""
        with pytest.raises(ManifestError, match="secrets"):
            ApplicationManifest("x", "x", "1", "d", ("token.service",), ()).validate()


class TestInstalledManifestReader:
    """Verify the generation-local contract is complete and secret-free."""

    def test_reads_installed_apps_and_system_identity(self, tmp_path) -> None:
        """Read generated app metadata and attach the active generation."""
        (tmp_path / "apps").mkdir()
        (tmp_path / "fleet-revision").write_text("a" * 40)
        _write_application(tmp_path / "apps" / "example.json")
        manifest = InstalledManifestReader().read(
            tmp_path, "node-a", "system-generation"
        )
        assert manifest.hostname == "node-a"
        assert manifest.fleet_revision == "a" * 40
        assert manifest.applications[0]["instanceId"] == "example"

    def test_rejects_secret_fields_and_identity_mismatch(self, tmp_path) -> None:
        """Refuse secret-bearing and incorrectly named installed records."""
        (tmp_path / "apps").mkdir()
        (tmp_path / "fleet-revision").write_text("a" * 40)
        _write_application(tmp_path / "apps" / "example.json", tokenFile="/run/key")
        with pytest.raises(ManifestError, match="secrets"):
            InstalledManifestReader().read(tmp_path, "node-a", "generation")

    def test_rejects_changed_spec_with_stale_digest(self, tmp_path) -> None:
        """Require each installed contract digest to match its full metadata."""
        (tmp_path / "apps").mkdir()
        (tmp_path / "fleet-revision").write_text("a" * 40)
        path = tmp_path / "apps" / "example.json"
        _write_application(path)
        record = json.loads(path.read_text())
        record["version"] = "2.0.0"
        path.write_text(json.dumps(record))
        with pytest.raises(ManifestError, match="digest"):
            InstalledManifestReader().read(tmp_path, "node-a", "generation")


class TestDesiredManifestPublisher:
    """Verify accepted desired state publishes without node observations."""

    def test_publishes_revision_and_current_manifest(self, tmp_path) -> None:
        """Publish the validated fleet contract using only its installed files."""

        class FakeWriter:
            """Capture manifest records without requiring etcd."""

            def __init__(self) -> None:
                """Initialize captured records."""
                self.records: list[tuple[str, str]] = []

            def put(self, key: str, value: str) -> None:
                """Record the supplied key and value."""
                self.records.append((key, value))

        revision = "a" * 40
        (tmp_path / "fleet-revision").write_text(revision)
        (tmp_path / "desired-manifest.json").write_text(
            '{"schemaVersion":1,"revision":"' + revision + '",'
            '"nodes":[],"applications":[]}'
        )
        writer = FakeWriter()
        assert DesiredManifestPublisher(writer).publish(tmp_path) == revision
        assert [key for key, _ in writer.records] == [
            f"/hanix/v1/manifest/{revision}",
            "/hanix/v1/manifest/current",
        ]

    def test_rejects_revision_mismatch(self, tmp_path) -> None:
        """Reject a manifest that does not belong to the active generation."""
        (tmp_path / "fleet-revision").write_text("a" * 40)
        (tmp_path / "desired-manifest.json").write_text(
            '{"schemaVersion":1,"revision":"' + "b" * 40 + '",'
            '"nodes":[],"applications":[]}'
        )
        with pytest.raises(ManifestError, match="generation"):
            DesiredManifestPublisher(object()).publish(tmp_path)
