"""Verify generic agent assignment expiry and process-session fencing."""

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
