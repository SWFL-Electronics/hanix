"""Tests for generation manifest publication in daemon startup paths."""

import hashlib
import json

from hanix.agentd import AgentDaemon
from hanix.controllerd import ControllerDaemon


class FakeWriter:
    """Capture durable etcd writes made by either daemon."""

    def __init__(self) -> None:
        """Initialize captured records."""
        self.records: list[tuple[str, str]] = []

    def put(self, key: str, value: str, lease: object = None) -> None:
        """Record a key and payload while ignoring optional liveness leases."""
        del lease
        self.records.append((key, value))


class TestDaemonManifestPublication:
    """Verify controller desired and agent installed startup records."""

    def test_controller_publishes_desired_state_without_node_sessions(
        self, tmp_path
    ) -> None:
        """Publish desired state from the active generation without a node list."""
        revision = "a" * 40
        (tmp_path / "fleet-revision").write_text(revision)
        (tmp_path / "desired-manifest.json").write_text(
            '{"schemaVersion":1,"revision":"' + revision + '",'
            '"nodes":[],"applications":[]}'
        )
        daemon = object.__new__(ControllerDaemon)
        daemon._client = FakeWriter()
        daemon._manifest_directory = tmp_path
        daemon._publish_desired_manifest()
        assert [key for key, _ in daemon._client.records] == [
            f"/hanix/v1/manifest/{revision}",
            "/hanix/v1/manifest/current",
        ]

    def test_agent_publishes_installed_contract_on_registration(self, tmp_path) -> None:
        """Publish installed specs independently of current assignments."""
        (tmp_path / "fleet-revision").write_text("b" * 40)
        (tmp_path / "apps").mkdir()
        application = {
            "schemaVersion": 1,
            "instanceId": "example",
            "appId": "org.example",
            "version": "1.0.0",
            "units": ["example.service"],
        }
        application["specDigest"] = hashlib.sha256(
            json.dumps(application, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        (tmp_path / "apps" / "example.json").write_text(
            json.dumps(application, sort_keys=True, separators=(",", ":"))
        )
        daemon = object.__new__(AgentDaemon)
        daemon._client = FakeWriter()
        daemon._manifest_directory = tmp_path
        daemon._node_id = "slave-a"
        daemon._hostname = "slave-a"
        daemon._publish_installed_manifest()
        key, payload = daemon._client.records[0]
        assert key == "/hanix/v1/installed/slave-a"
        record = json.loads(payload)
        assert record["fleetRevision"] == "b" * 40
        assert record["applications"][0]["instanceId"] == "example"
