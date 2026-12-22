"""Verify generic agent assignment expiry and process-session fencing."""

import json
from pathlib import Path

import pytest
from etcd3.exceptions import ConnectionFailedError

from hanix.agentd import AgentDaemon


class TestAgentAssignment:
    """Reject missing, stale, expired, or incompatible app ownership."""

    def _daemon(self) -> AgentDaemon:
        """Create an agent with only the identities needed by the predicate."""
        daemon = object.__new__(AgentDaemon)
        daemon._node_id = "slave-a"
        daemon._session_id = "boot-b"
        return daemon

    def test_assignment_requires_live_matching_generation_and_spec(self) -> None:
        """Accept only current, unexpired assignment for the installed spec."""
        daemon = self._daemon()
        application = {"specDigest": "digest", "storageRequired": False}
        assignment = {
            "desiredState": "running",
            "node_id": "slave-a",
            "session_id": "boot-b",
            "generation": 4,
            "specDigest": "digest",
            "expiresAt": 200,
        }
        assert daemon._assignment_is_current(assignment, application, 4, 100)
        assert not daemon._assignment_is_current({}, application, 0, 100)
        assert not daemon._assignment_is_current(assignment, application, 5, 100)
        assert not daemon._assignment_is_current(
            {**assignment, "expiresAt": 100}, application, 0, 100
        )
        assert not daemon._assignment_is_current(
            {**assignment, "session_id": "old-boot"}, application, 0, 100
        )
        assert not daemon._assignment_is_current(
            {**assignment, "specDigest": "old-spec"}, application, 0, 100
        )

    def test_status_distinguishes_unhealthy_from_starting_and_failed(self) -> None:
        """Expose live probe failure separately from startup and unit failure."""
        daemon = self._daemon()
        assert daemon._unit_status(True, "activating", False, False) == "starting"
        assert daemon._unit_status(True, "active", False, False, True) == "unhealthy"
        assert daemon._unit_status(True, "failed", False, False) == "failed"
        assert daemon._unit_status(False, "inactive", False, False) == "stopped"

    def test_revoking_durable_owner_never_authorizes_start(self) -> None:
        """Use prior owner identity for fencing evidence only."""
        daemon = self._daemon()
        application = {"specDigest": "digest", "storageRequired": False}
        owner = {
            "desiredState": "revoking",
            "node_id": "slave-a",
            "session_id": "boot-b",
            "generation": 4,
            "specDigest": "digest",
            "expiresAt": 200,
        }

        assert not daemon._assignment_is_current(owner, application, 0, 100)

    def test_declared_storage_is_verified_even_without_required_flag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Gate every declared persistent path against its actual mount identity."""
        daemon = self._daemon()
        records = [
            {
                "mountPath": "/srv/hanix",
                "source": "192.0.2.1:/",
                "filesystem": "nfs4",
            }
        ]
        mountinfo = "35 25 0:32 / /srv/hanix rw - nfs4 192.0.2.1:/ rw,vers=4.2\n"

        def read_text(path: Path, *args, **kwargs) -> str:
            if str(path) == "/etc/hanix/storage-mounts.json":
                return json.dumps(records)
            if str(path) == "/proc/self/mountinfo":
                return mountinfo
            raise AssertionError("unexpected storage verification path")

        monkeypatch.setattr(Path, "read_text", read_text)
        app = {"storage": ["/srv/hanix/apps/portal"], "storageRequired": False}
        assert daemon._storage_available(app)

        records[0]["source"] = "192.0.2.2:/"
        assert not daemon._storage_available(app)

    def test_transient_etcd_failure_renews_session_before_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Keep workloads running when etcd recovers inside the session TTL."""
        daemon = self._daemon()
        daemon._client = type("Client", (), {"connect": lambda _self: None})()

        class Heartbeat:
            """Record the test agent's lease operations."""

            renewals = 0

            def register(self, ttl: int) -> str:
                assert ttl == AgentDaemon._SESSION_TTL
                return "boot-b"

            def heartbeat(self) -> None:
                self.renewals += 1

        heartbeat = Heartbeat()
        daemon._heartbeat = heartbeat
        daemon._interval = 1
        daemon._publish_installed_manifest = lambda: None
        daemon._sync_caddy_routes = lambda: None
        daemon._stop_installed_applications = lambda: pytest.fail(
            "transient etcd errors must not stop workloads"
        )
        attempts = 0

        def publish() -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ConnectionFailedError("leader changed")
            raise KeyboardInterrupt

        daemon._publish_observations = publish
        monkeypatch.setattr("hanix.agentd.time.sleep", lambda _seconds: None)

        with pytest.raises(KeyboardInterrupt):
            daemon.run()

        assert attempts == 2
        assert heartbeat.renewals == 1
