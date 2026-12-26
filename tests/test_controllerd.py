"""Verify generic, leader-fenced app assignment and failover reconciliation."""

import json

from hanix.controllerd import ControllerDaemon


class MemoryClient:
    """Provide atomic assignment CAS and durable failure records."""

    def __init__(self, records: tuple[tuple[str, bytes], ...]) -> None:
        """Initialize an empty assignment store and observations."""
        self.records = records
        self.values: dict[str, bytes] = {}

    def get(self, key: str) -> bytes | None:
        """Read one durable record."""
        return self.values.get(key)

    def get_prefix(self, prefix: str) -> tuple[tuple[str, bytes], ...]:
        """Read snapshot records and writes below one etcd prefix."""
        return tuple(
            sorted(
                [(key, value) for key, value in self.records if key.startswith(prefix)]
                + [
                    (key, value)
                    for key, value in self.values.items()
                    if key.startswith(prefix)
                ]
            )
        )

    def put(self, key: str, value: str, lease: object | None = None) -> None:
        """Store a controller observation."""
        del lease
        self.values[key] = value.encode()

    def replace_assignment_if_leader(
        self,
        key: str,
        expected: bytes | None,
        value: str,
        owner_key: str,
        session: str,
        lease: object,
    ) -> bool:
        """Compare expected assignment before applying the leader write."""
        del session, lease
        if self.values.get(key) != expected:
            return False
        self.values[key] = value.encode()
        self.values[owner_key] = value.encode()
        return True

    def delete_assignment_if_leader(
        self, key: str, expected: bytes, session: str
    ) -> bool:
        """Delete only the exact released assignment under the leader fence."""
        del session
        if self.values.get(key) != expected:
            return False
        self.values.pop(key, None)
        return True

    def delete_owner_if_leader(self, key: str, expected: bytes, session: str) -> bool:
        """Delete only the exact durable owner under the current leader fence."""
        del session
        if self.values.get(key) != expected:
            return False
        self.values.pop(key, None)
        return True


class FakeLeader:
    """Supply the current leadership fence to assignment writes."""

    session_id = "leader-session"
    lease = object()


class TestControllerReconciliation:
    """Check generic placement, owner retention, failure and safe handoff."""

    def _daemon(self, records: tuple[tuple[str, bytes], ...]) -> ControllerDaemon:
        """Build an isolated controller over a deterministic cluster snapshot."""
        daemon = object.__new__(ControllerDaemon)
        daemon._client = MemoryClient(records)
        daemon._leader = FakeLeader()
        daemon._interval = 10
        return daemon

    def _snapshot(self, failed: bool = False) -> tuple[tuple[str, bytes], ...]:
        """Return two installed eligible workers and one observed owner."""
        values = [
            ("/hanix/v1/nodes/slave-a/identity", b'{"role":"slave"}'),
            ("/hanix/v1/nodes/slave-a/session/boot-a", b"1"),
            (
                "/hanix/v1/nodes/slave-a/resources",
                b'{"memoryBytes":10,"diskBytes":10,"cpuCount":2,"cpuPercent":0}',
            ),
            (
                "/hanix/v1/installed/slave-a",
                b'{"applications":[{"instanceId":"web","specDigest":"digest"}]}',
            ),
            ("/hanix/v1/nodes/slave-b/identity", b'{"role":"slave"}'),
            ("/hanix/v1/nodes/slave-b/session/boot-b", b"1"),
            (
                "/hanix/v1/nodes/slave-b/resources",
                b'{"memoryBytes":20,"diskBytes":20,"cpuCount":4,"cpuPercent":0}',
            ),
            (
                "/hanix/v1/installed/slave-b",
                b'{"applications":[{"instanceId":"web","specDigest":"digest"}]}',
            ),
        ]
        status = {
            "status": "failed" if failed else "healthy",
            "ready": not failed,
            "released": failed,
            "sessionId": "boot-a",
            "ownerSessionId": "boot-a",
            "generation": 1,
            "specDigest": "digest",
            "observedAt": 100,
        }
        values.append(("/hanix/v1/nodes/slave-a/apps/web", json.dumps(status).encode()))
        return tuple(values)

    def _app(self) -> dict[str, object]:
        """Return a new app contract without portal-specific details."""
        return {
            "instanceId": "web",
            "specDigest": "digest",
            "eligibleNodes": ["slave-a", "slave-b"],
            "mainUnit": "web.service",
            "resources": {"cpuShares": 100, "memoryBytes": None, "diskBytes": None},
        }

    def test_routes_require_fresh_ready_owner_and_follow_declared_policy(self) -> None:
        """Publish declared VIP route only for its current ready assignment."""
        daemon = self._daemon(self._snapshot())
        assignment = {
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 4,
            "specDigest": "digest",
            "desiredState": "running",
            "expiresAt": 130,
        }
        daemon._client.values["/hanix/v1/assignments/web"] = json.dumps(
            assignment
        ).encode()
        observed = {
            "status": "healthy",
            "ready": True,
            "sessionId": "boot-a",
            "generation": 4,
            "specDigest": "digest",
            "observedAt": 99,
        }
        records = self._snapshot() + (
            ("/hanix/v1/nodes/slave-a/identity", b'{"address":"192.0.2.10"}'),
            ("/hanix/v1/nodes/slave-a/apps/web", json.dumps(observed).encode()),
        )
        app = {
            **self._app(),
            "port": 8080,
            "web": {"enable": True, "serveVip": True, "domain": "app.test"},
            "sso": {"enable": True, "provider": "oidc"},
        }

        daemon._publish_routes({"web": app}, records, 100)
        route_set = json.loads(daemon._client.values["/hanix/v1/routes/current"])
        assert route_set["routes"] == [
            {
                "instanceId": "web",
                "domain": "app.test",
                "port": 8080,
                "protocol": "http",
                "sso": {"enable": True, "provider": "oidc"},
                "nodeId": "slave-a",
                "address": "192.0.2.10",
                "generation": 4,
                "specDigest": "digest",
                "expiresAt": 130,
            }
        ]

        observed["status"] = "failed"
        failed = records + (
            ("/hanix/v1/nodes/slave-a/apps/web", json.dumps(observed).encode()),
        )
        daemon._publish_routes({"web": app}, failed, 100)
        route_set = json.loads(daemon._client.values["/hanix/v1/routes/current"])
        assert route_set["routes"] == []

    def test_new_app_is_assigned_to_best_installed_eligible_node(self) -> None:
        """Choose the highest-capacity eligible worker with the matching spec."""
        daemon = self._daemon(self._snapshot())
        daemon._reconcile_application(
            "web",
            self._app(),
            "a" * 40,
            {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}},
            {"slave-a": "boot-a", "slave-b": "boot-b"},
            {
                "slave-a": {"web": {"specDigest": "digest"}},
                "slave-b": {"web": {"specDigest": "digest"}},
            },
            self._snapshot(),
            100,
        )
        assignment = json.loads(daemon._client.values["/hanix/v1/assignments/web"])
        assert assignment["node_id"] == "slave-b"
        assert assignment["generation"] == 1
        assert assignment["specDigest"] == "digest"
        assert assignment["expiresAt"] == 150

    def test_startup_lease_covers_the_configured_timeout(self) -> None:
        """Keep a slow application owner leased throughout its startup window."""
        daemon = self._daemon(self._snapshot())
        app = {**self._app(), "startupTimeout": 300}
        daemon._reconcile_application(
            "web",
            app,
            "a" * 40,
            {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}},
            {"slave-a": "boot-a", "slave-b": "boot-b"},
            {
                "slave-a": {"web": {"specDigest": "digest"}},
                "slave-b": {"web": {"specDigest": "digest"}},
            },
            self._snapshot(),
            100,
        )

        assignment = json.loads(daemon._client.values["/hanix/v1/assignments/web"])
        assert assignment["startupTimeout"] == 300
        assert assignment["expiresAt"] == 420

    def test_healthy_assignment_publishes_healthy_application_state(self) -> None:
        """Publish live healthy status after matching owner readiness."""
        daemon = self._daemon(self._snapshot())
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 1,
            "specDigest": "digest",
            "desiredState": "running",
            "expiresAt": 130,
        }
        daemon._client.values["/hanix/v1/assignments/web"] = json.dumps(
            assignment
        ).encode()
        daemon._reconcile_application(
            "web",
            self._app(),
            "a" * 40,
            {},
            {},
            {},
            self._snapshot(),
            100,
        )
        status = json.loads(daemon._client.values["/hanix/v1/apps/web/status"])
        assert status == {
            "generation": 1,
            "nodeId": "slave-a",
            "observedAt": 100,
            "specDigest": "digest",
            "state": "healthy",
        }

    def test_live_loop_consumes_desired_and_installed_manifests(self) -> None:
        """Schedule app IDs and digests from accepted etcd manifests."""
        snapshot = self._snapshot()
        daemon = self._daemon(snapshot)
        daemon._client.values["/hanix/v1/manifest/current"] = json.dumps(
            {"revision": "a" * 40, "applications": [self._app()]}
        ).encode()
        daemon._reconcile_applications()
        assignment = json.loads(daemon._client.values["/hanix/v1/assignments/web"])
        assert assignment["node_id"] == "slave-b"
        assert assignment["desiredRevision"] == "a" * 40

    def test_resource_requirements_filter_and_rank_workers(self) -> None:
        """Select the most available node that meets all declared needs."""
        daemon = self._daemon(self._snapshot())
        identities = {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}}
        sessions = {"slave-a": "boot-a", "slave-b": "boot-b"}

        assert daemon._rank_eligible_nodes(
            identities, sessions, self._snapshot(), {"cpuShares": 100}
        ) == ["slave-b", "slave-a"]
        assert daemon._rank_eligible_nodes(
            identities,
            sessions,
            self._snapshot(),
            {"cpuShares": 100, "memoryBytes": 15, "diskBytes": 15},
        ) == ["slave-b"]

    def test_insufficient_resources_publish_a_meaningful_blocked_state(self) -> None:
        """Do not assign an app when every live worker lacks CPU capacity."""
        daemon = self._daemon(self._snapshot())
        app = {**self._app(), "resources": {"cpuShares": 5000}}
        daemon._reconcile_application(
            "web",
            app,
            "a" * 40,
            {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}},
            {"slave-a": "boot-a", "slave-b": "boot-b"},
            {
                "slave-a": {"web": {"specDigest": "digest"}},
                "slave-b": {"web": {"specDigest": "digest"}},
            },
            self._snapshot(),
            100,
        )

        status = json.loads(daemon._client.values["/hanix/v1/apps/web/status"])
        assert status["state"] == "blocked"
        assert status["reason"] == "insufficient resources on eligible nodes"
        assert "/hanix/v1/assignments/web" not in daemon._client.values

    def test_failed_owner_is_revoked_before_generation_bound_takeover(self) -> None:
        """Persist the failed node, await release proof, then move generation."""
        snapshot = self._snapshot(failed=True)
        daemon = self._daemon(snapshot)
        current = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 1,
            "specDigest": "digest",
            "desiredState": "running",
            "expiresAt": 130,
        }
        key = "/hanix/v1/assignments/web"
        daemon._client.values[key] = json.dumps(current).encode()
        arguments = (
            "web",
            self._app(),
            "a" * 40,
            {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}},
            {"slave-a": "boot-a", "slave-b": "boot-b"},
            {
                "slave-a": {"web": {"specDigest": "digest"}},
                "slave-b": {"web": {"specDigest": "digest"}},
            },
            snapshot,
            100,
        )
        daemon._reconcile_application(*arguments)
        revoked = json.loads(daemon._client.values[key])
        assert revoked["desiredState"] == "revoking"
        assert "/hanix/v1/apps/web/failures/slave-a" in daemon._client.values
        daemon._reconcile_application(*arguments)
        moved = json.loads(daemon._client.values[key])
        assert moved["node_id"] == "slave-b"
        assert moved["generation"] == 2

    def test_controller_restart_recovers_live_durable_owner(self) -> None:
        """Reattach the same healthy owner after its leader lease disappears."""
        daemon = self._daemon(self._snapshot())
        owner = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 7,
            "specDigest": "digest",
            "desiredState": "running",
            "issuedAt": 90,
            "expiresAt": 130,
            "startupTimeout": 30,
        }
        daemon._client.values["/hanix/v1/owners/web"] = json.dumps(owner).encode()
        daemon._reconcile_application(
            "web",
            self._app(),
            "a" * 40,
            {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}},
            {"slave-a": "boot-a", "slave-b": "boot-b"},
            {
                "slave-a": {"web": {"specDigest": "digest"}},
                "slave-b": {"web": {"specDigest": "digest"}},
            },
            self._snapshot(),
            100,
        )
        recovered = json.loads(daemon._client.values["/hanix/v1/assignments/web"])
        assert recovered["node_id"] == "slave-a"
        assert recovered["generation"] == 7

    def test_missing_observation_stays_starting_during_bounded_grace(self) -> None:
        """Do not treat an unobserved unit as healthy during startup grace."""
        daemon = self._daemon(())
        assignment = {
            "issuedAt": 100,
            "startupTimeout": 30,
            "expiresAt": 130,
        }
        assert daemon._assignment_state("web", assignment, (), 110) == "starting"
        assert daemon._assignment_state("web", assignment, (), 140) == "unhealthy"

    def test_only_fresh_ready_units_are_healthy(self) -> None:
        """Require readiness and matching current owner evidence for health."""
        daemon = self._daemon(())
        assignment = {
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 2,
            "specDigest": "digest",
            "issuedAt": 90,
            "startupTimeout": 30,
            "expiresAt": 130,
        }

        def observed(status: str, ready: bool) -> tuple[tuple[str, bytes], ...]:
            return (
                (
                    "/hanix/v1/nodes/slave-a/apps/web",
                    json.dumps(
                        {
                            "status": status,
                            "ready": ready,
                            "sessionId": "boot-a",
                            "generation": 2,
                            "specDigest": "digest",
                            "observedAt": 100,
                        }
                    ).encode(),
                ),
            )

        assert (
            daemon._assignment_state(
                "web", assignment, observed("starting", False), 100
            )
            == "starting"
        )
        assert (
            daemon._assignment_state("web", assignment, observed("healthy", False), 100)
            == "unhealthy"
        )
        assert (
            daemon._assignment_state("web", assignment, observed("healthy", True), 100)
            == "healthy"
        )

    def test_starting_assignment_never_publishes_healthy(self) -> None:
        """Keep app state starting until its unit and readiness are verified."""
        snapshot = tuple(
            (
                key,
                json.dumps(
                    {**json.loads(value), "status": "starting", "ready": False}
                ).encode(),
            )
            if key == "/hanix/v1/nodes/slave-a/apps/web"
            else (key, value)
            for key, value in self._snapshot()
        )
        daemon = self._daemon(snapshot)
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 1,
            "specDigest": "digest",
            "desiredState": "running",
            "issuedAt": 90,
            "expiresAt": 130,
            "startupTimeout": 30,
        }
        daemon._client.values["/hanix/v1/assignments/web"] = json.dumps(
            assignment
        ).encode()
        daemon._reconcile_application(
            "web", self._app(), "a" * 40, {}, {}, {}, snapshot, 120
        )

        state = json.loads(daemon._client.values["/hanix/v1/apps/web/status"])
        assert state["state"] == "starting"
        refreshed = json.loads(daemon._client.values["/hanix/v1/assignments/web"])
        assert refreshed == {**assignment, "expiresAt": 170}

    def test_node_drain_revokes_owner_and_reassigns_away(self) -> None:
        """Do not renew or reuse a worker while its maintenance lease exists."""
        daemon = self._daemon(self._snapshot())
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 4,
            "specDigest": "digest",
            "desiredState": "running",
            "expiresAt": 130,
            "unit": "web.service",
        }
        key = "/hanix/v1/assignments/web"
        daemon._client.values[key] = json.dumps(assignment).encode()
        identities = {
            "slave-a": {"role": "slave", "maintenance": True},
            "slave-b": {"role": "slave"},
        }
        installed = {
            "slave-a": {"web": {"specDigest": "digest"}},
            "slave-b": {"web": {"specDigest": "digest"}},
        }
        sessions = {"slave-a": "boot-a", "slave-b": "boot-b"}
        daemon._reconcile_application(
            "web",
            self._app(),
            "a" * 40,
            identities,
            sessions,
            installed,
            self._snapshot(),
            100,
        )
        revoked = json.loads(daemon._client.values[key])
        assert revoked["desiredState"] == "revoking"

        proof = {
            "released": True,
            "sessionId": "boot-a",
            "ownerSessionId": "boot-a",
            "generation": 4,
            "observedAt": 100,
        }
        proof_records = tuple(
            (key, value)
            for key, value in self._snapshot()
            if key != "/hanix/v1/nodes/slave-a/apps/web"
        ) + (("/hanix/v1/nodes/slave-a/apps/web", json.dumps(proof).encode()),)
        daemon._reconcile_application(
            "web",
            self._app(),
            "a" * 40,
            identities,
            sessions,
            installed,
            proof_records,
            100,
        )
        moved = json.loads(daemon._client.values[key])
        assert moved["node_id"] == "slave-b"

    def test_released_durable_owner_recovers_when_assignment_expired(self) -> None:
        """Reassign an owner record after its revoked assignment expires."""
        daemon = self._daemon(self._snapshot())
        owner = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "old-boot",
            "generation": 4,
            "desiredState": "revoking",
        }
        key = "/hanix/v1/owners/web"
        daemon._client.values[key] = json.dumps(owner).encode()
        proof = {
            "released": True,
            "sessionId": "boot-a",
            "ownerSessionId": "old-boot",
            "generation": 4,
            "observedAt": 100,
        }
        snapshot = tuple(
            (record_key, value)
            for record_key, value in self._snapshot()
            if record_key != "/hanix/v1/nodes/slave-a/apps/web"
        ) + (("/hanix/v1/nodes/slave-a/apps/web", json.dumps(proof).encode()),)
        daemon._reconcile_application(
            "web",
            self._app(),
            "a" * 40,
            {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}},
            {"slave-a": "boot-a", "slave-b": "boot-b"},
            {
                "slave-a": {"web": {"specDigest": "digest"}},
                "slave-b": {"web": {"specDigest": "digest"}},
            },
            snapshot,
            100,
        )
        assignment = json.loads(daemon._client.values["/hanix/v1/assignments/web"])
        assert assignment["node_id"] == "slave-b"
        assert assignment["generation"] == 5

    def test_legacy_release_requires_matching_fenced_generation(self) -> None:
        """Accept an SSH fence only for the exact old owner generation."""
        daemon = self._daemon(())
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "old-boot",
            "generation": 4,
            "desiredState": "revoking",
        }
        proof = {
            "released": True,
            "sessionId": "old-boot",
            "ownerSessionId": "old-boot",
            "generation": 4,
            "observedAt": 100,
        }
        records = (("/hanix/v1/nodes/slave-a/apps/web", json.dumps(proof).encode()),)
        assert daemon._release_proven("web", assignment, records, 100)
        stale = {**proof, "generation": 3}
        stale_records = (
            ("/hanix/v1/nodes/slave-a/apps/web", json.dumps(stale).encode()),
        )
        assert not daemon._release_proven("web", assignment, stale_records, 100)

    def test_changed_agent_session_alone_does_not_prove_release(self) -> None:
        """Keep failover blocked until the old service is stopped or fenced."""
        daemon = self._daemon((("/hanix/v1/nodes/slave-a/session/new-boot", b"1"),))
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "old-boot",
            "generation": 4,
            "desiredState": "revoking",
        }
        assert not daemon._release_proven(
            "web", assignment, daemon._client.records, 100
        )

    def test_systemd_inactive_unit_proves_fenced_old_owner(self) -> None:
        """Require fresh current-session systemd proof for session recovery."""
        daemon = self._daemon(
            (
                ("/hanix/v1/nodes/slave-a/session/new-boot", b"1"),
                (
                    "/hanix/v1/nodes/slave-a/apps/web",
                    json.dumps(
                        {
                            "fenced": True,
                            "sessionId": "new-boot",
                            "specDigest": "digest",
                            "observedAt": 100,
                        }
                    ).encode(),
                ),
                (
                    "/hanix/v1/nodes/slave-a/units/web.service",
                    json.dumps(
                        {
                            "fenced": True,
                            "activeState": "inactive",
                            "sessionId": "new-boot",
                            "specDigest": "digest",
                            "observedAt": 100,
                        }
                    ).encode(),
                ),
            )
        )
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "old-boot",
            "generation": 4,
            "specDigest": "digest",
            "unit": "web.service",
            "desiredState": "revoking",
        }
        assert daemon._release_proven("web", assignment, daemon._client.records, 100)

    def test_systemd_inactive_unit_is_required_for_new_session_proof(self) -> None:
        """Reject session recovery if systemd still reports a running unit."""
        daemon = self._daemon(
            (
                ("/hanix/v1/nodes/slave-a/session/new-boot", b"1"),
                (
                    "/hanix/v1/nodes/slave-a/apps/web",
                    json.dumps(
                        {
                            "fenced": True,
                            "sessionId": "new-boot",
                            "specDigest": "digest",
                            "observedAt": 100,
                        }
                    ).encode(),
                ),
                (
                    "/hanix/v1/nodes/slave-a/units/web.service",
                    json.dumps(
                        {
                            "fenced": False,
                            "activeState": "active",
                            "sessionId": "new-boot",
                            "specDigest": "digest",
                            "observedAt": 100,
                        }
                    ).encode(),
                ),
            )
        )
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "old-boot",
            "generation": 4,
            "specDigest": "digest",
            "unit": "web.service",
            "desiredState": "revoking",
        }
        assert not daemon._release_proven(
            "web", assignment, daemon._client.records, 100
        )

    def test_changed_application_spec_releases_old_owner_before_replacement(
        self,
    ) -> None:
        """Never retain an old version when the accepted spec changes."""
        snapshot = self._snapshot()
        daemon = self._daemon(snapshot)
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 4,
            "specDigest": "digest",
            "desiredState": "running",
            "expiresAt": 130,
        }
        key = "/hanix/v1/assignments/web"
        daemon._client.values[key] = json.dumps(assignment).encode()
        app = {**self._app(), "specDigest": "new-digest"}
        installed = {
            "slave-a": {"web": {"specDigest": "new-digest"}},
            "slave-b": {"web": {"specDigest": "new-digest"}},
        }
        arguments = (
            "web",
            app,
            "a" * 40,
            {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}},
            {"slave-a": "boot-a", "slave-b": "boot-b"},
            installed,
            snapshot,
            100,
        )
        daemon._reconcile_application(*arguments)
        assert json.loads(daemon._client.values[key])["desiredState"] == "revoking"

        proof = {
            "released": True,
            "sessionId": "boot-a",
            "ownerSessionId": "boot-a",
            "generation": 4,
            "observedAt": 100,
        }
        released = tuple(
            (record_key, value)
            for record_key, value in snapshot
            if record_key != "/hanix/v1/nodes/slave-a/apps/web"
        ) + (("/hanix/v1/nodes/slave-a/apps/web", json.dumps(proof).encode()),)
        daemon._reconcile_application(*arguments[:-2], released, 101)
        replacement = json.loads(daemon._client.values[key])
        assert replacement["specDigest"] == "new-digest"
        assert replacement["node_id"] == "slave-b"

    def test_ineligible_owner_is_released_before_relocation(self) -> None:
        """Fence an owner excluded by the current group placement before moving."""
        snapshot = self._snapshot()
        daemon = self._daemon(snapshot)
        key = "/hanix/v1/assignments/web"
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 4,
            "specDigest": "digest",
            "desiredState": "running",
            "expiresAt": 130,
        }
        daemon._client.values[key] = json.dumps(assignment).encode()
        app = {**self._app(), "eligibleNodes": ["slave-b"]}
        arguments = (
            "web",
            app,
            "a" * 40,
            {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}},
            {"slave-a": "boot-a", "slave-b": "boot-b"},
            {
                "slave-a": {"web": {"specDigest": "digest"}},
                "slave-b": {"web": {"specDigest": "digest"}},
            },
            snapshot,
            100,
        )

        daemon._reconcile_application(*arguments)
        assert json.loads(daemon._client.values[key])["desiredState"] == "revoking"
        assert json.loads(daemon._client.values[key])["node_id"] == "slave-a"

        proof = {
            "released": True,
            "sessionId": "boot-a",
            "ownerSessionId": "boot-a",
            "generation": 4,
            "observedAt": 100,
        }
        released = tuple(
            (record_key, value)
            for record_key, value in snapshot
            if record_key != "/hanix/v1/nodes/slave-a/apps/web"
        ) + (("/hanix/v1/nodes/slave-a/apps/web", json.dumps(proof).encode()),)
        daemon._reconcile_application(*arguments[:-2], released, 101)
        replacement = json.loads(daemon._client.values[key])
        assert replacement["node_id"] == "slave-b"
        assert replacement["generation"] == 5

    def test_dependencies_require_fresh_healthy_provider(self) -> None:
        """Reject missing and stale provider status before assigning a consumer."""
        daemon = self._daemon(())
        assert not daemon._dependency_ready("database", 100)
        daemon._client.values["/hanix/v1/apps/database/status"] = json.dumps(
            {"state": "healthy", "observedAt": 99}
        ).encode()
        assert daemon._dependency_ready("database", 100)
        assert not daemon._dependency_ready("database", 140)

    def test_dependency_loss_revokes_existing_owner(self) -> None:
        """Stop a dependent app safely when its provider becomes unavailable."""
        daemon = self._daemon(())
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 3,
            "specDigest": "digest",
            "desiredState": "running",
            "expiresAt": 130,
        }
        raw = json.dumps(assignment).encode()
        daemon._client.values["/hanix/v1/assignments/web"] = raw
        daemon._reconcile_application(
            "web",
            {**self._app(), "dependencies": ["database"]},
            "a" * 40,
            {},
            {},
            {},
            (),
            100,
        )
        revoked = json.loads(daemon._client.values["/hanix/v1/assignments/web"])
        assert revoked["desiredState"] == "revoking"
        status = json.loads(daemon._client.values["/hanix/v1/apps/web/status"])
        assert status["state"] == "blocked"

    def test_revoked_dependent_releases_while_blocked(self) -> None:
        """Finish safe revocation while blocked, then place after recovery."""
        daemon = self._daemon(self._snapshot())
        assignment = {
            "instance": "web",
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 3,
            "specDigest": "digest",
            "desiredState": "running",
            "expiresAt": 130,
        }
        key = "/hanix/v1/assignments/web"
        daemon._client.values[key] = json.dumps(assignment).encode()
        app = {**self._app(), "dependencies": ["database"]}
        identities = {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}}
        sessions = {"slave-a": "boot-a", "slave-b": "boot-b"}
        installed = {
            "slave-a": {"web": {"specDigest": "digest"}},
            "slave-b": {"web": {"specDigest": "digest"}},
        }
        daemon._reconcile_application(
            "web", app, "a" * 40, identities, sessions, installed, self._snapshot(), 100
        )
        assert json.loads(daemon._client.values[key])["desiredState"] == "revoking"

        proof = {
            "released": True,
            "sessionId": "boot-a",
            "ownerSessionId": "boot-a",
            "generation": 3,
            "observedAt": 101,
        }
        released = tuple(
            (record_key, value)
            for record_key, value in self._snapshot()
            if record_key != "/hanix/v1/nodes/slave-a/apps/web"
        ) + (("/hanix/v1/nodes/slave-a/apps/web", json.dumps(proof).encode()),)
        daemon._reconcile_application(
            "web", app, "a" * 40, identities, sessions, installed, released, 101
        )
        assert key not in daemon._client.values
        blocked = json.loads(daemon._client.values["/hanix/v1/apps/web/status"])
        assert blocked["state"] == "blocked"

        daemon._client.values["/hanix/v1/apps/database/status"] = json.dumps(
            {"state": "healthy", "observedAt": 102}
        ).encode()
        daemon._reconcile_application(
            "web", app, "a" * 40, identities, sessions, installed, released, 103
        )
        replacement = json.loads(daemon._client.values[key])
        assert replacement["generation"] == 4
        assert replacement["node_id"] == "slave-b"

    def test_failure_cooldown_exhausts_then_resets_candidate(self) -> None:
        """Block exhausted nodes during cooldown and permit a later retry."""
        daemon = self._daemon(self._snapshot())
        for node in ("slave-a", "slave-b"):
            daemon._client.values[f"/hanix/v1/apps/web/failures/{node}"] = json.dumps(
                {"specDigest": "digest", "attempts": 2, "retryAfter": 130}
            ).encode()
        assert daemon._failed_for_spec("web", "slave-a", "digest", 100)
        assert not daemon._failed_for_spec("web", "slave-a", "digest", 130)
        daemon._reconcile_application(
            "web",
            self._app(),
            "a" * 40,
            {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}},
            {"slave-a": "boot-a", "slave-b": "boot-b"},
            {
                "slave-a": {"web": {"specDigest": "digest"}},
                "slave-b": {"web": {"specDigest": "digest"}},
            },
            self._snapshot(),
            100,
        )
        failed = json.loads(daemon._client.values["/hanix/v1/apps/web/status"])
        assert failed["state"] == "failed"
        assert failed["reason"] == "all eligible nodes failed; retry cooldown active"
        daemon._reconcile_application(
            "web",
            self._app(),
            "a" * 40,
            {"slave-a": {"role": "slave"}, "slave-b": {"role": "slave"}},
            {"slave-a": "boot-a", "slave-b": "boot-b"},
            {
                "slave-a": {"web": {"specDigest": "digest"}},
                "slave-b": {"web": {"specDigest": "digest"}},
            },
            self._snapshot(),
            130,
        )
        assert "/hanix/v1/assignments/web" in daemon._client.values

    def test_removed_owner_requires_exact_fresh_release_before_cleanup(self) -> None:
        """Retain removed-app fencing until its owner session is released."""
        daemon = self._daemon(())
        owner = {
            "instance": "removed-app",
            "node_id": "slave-a",
            "session_id": "boot-a",
            "generation": 8,
            "unit": "removed-app.service",
        }
        owner_key = "/hanix/v1/owners/removed-app"
        proof_key = "/hanix/v1/nodes/slave-a/apps/removed-app"
        daemon._client.values[owner_key] = json.dumps(owner).encode()
        daemon._client.values[proof_key] = json.dumps(
            {
                "released": True,
                "sessionId": "boot-a",
                "ownerSessionId": "boot-a",
                "generation": 8,
                "observedAt": 100,
            }
        ).encode()

        daemon._cleanup_removed_owners({}, 100)

        assert owner_key not in daemon._client.values

        daemon._client.values[owner_key] = json.dumps(owner).encode()
        daemon._client.values[proof_key] = json.dumps(
            {
                "released": True,
                "sessionId": "new-boot",
                "ownerSessionId": "boot-a",
                "generation": 7,
                "observedAt": 100,
            }
        ).encode()
        daemon._cleanup_removed_owners({}, 100)
        assert owner_key in daemon._client.values
