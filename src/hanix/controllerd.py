"""Executable controller leadership loop."""

import argparse
import json
import math
import signal
import time
from pathlib import Path
from threading import Event
from typing import cast

from hanix.etcd import EtcdClient, EtcdEndpoint
from hanix.leader import LeaderElector
from hanix.manifest import DesiredManifestPublisher, ManifestError


class ControllerDaemon:
    """Acquire and renew the controller lease while the node is eligible."""

    def __init__(self, arguments: argparse.Namespace) -> None:
        """Build the etcd client and lease-bound controller identity."""
        self._client = EtcdClient(
            tuple(EtcdEndpoint(item, 2379) for item in arguments.endpoint)
        )
        self._leader = LeaderElector(
            self._client, arguments.controller_id, arguments.session_id
        )
        self._interval = arguments.interval
        self._manifest_directory = Path("/etc/hanix")
        self._stop = Event()

    def run(self) -> None:
        """Connect and maintain leadership with loss treated as fatal."""
        self._client.connect()
        signal.signal(signal.SIGTERM, self._request_stop)
        signal.signal(signal.SIGINT, self._request_stop)
        try:
            if not self._leader.acquire(ttl=60):
                raise RuntimeError("controller leadership is already held")
            self._publish_desired_manifest()
            self._leader.renew()
            while not self._stop.wait(self._interval):
                self._leader.renew()
                self._reconcile_applications()
                self._leader.renew()
        finally:
            self._leader.release()
            self._client.close()

    def _request_stop(self, signum: int, _frame: object) -> None:
        """Request graceful lease release for a process termination signal."""
        del signum
        self._stop.set()

    def _publish_desired_manifest(self) -> None:
        """Publish the accepted immutable fleet contract before scheduling."""
        try:
            DesiredManifestPublisher(self._client).publish(self._manifest_directory)
        except ManifestError as error:
            raise RuntimeError(str(error)) from error

    def _reconcile_applications(self) -> None:
        """Reconcile every desired app using installed contracts and observations."""
        raw = self._client.get("/hanix/v1/manifest/current")
        if raw is None:
            raise RuntimeError("accepted desired manifest is unavailable")
        desired = json.loads(raw)
        if not isinstance(desired, dict) or not isinstance(
            desired.get("applications"), list
        ):
            raise RuntimeError("accepted desired manifest is invalid")
        applications = {
            app["instanceId"]: app
            for app in desired["applications"]
            if isinstance(app, dict) and isinstance(app.get("instanceId"), str)
        }
        nodes = self._client.get_prefix("/hanix/v1/nodes/") + self._client.get_prefix(
            "/hanix/v1/installed/"
        )
        identities: dict[str, dict[str, object]] = {}
        sessions: dict[str, str] = {}
        installed: dict[str, dict[str, dict[str, object]]] = {}
        for key, raw in nodes:
            parts = key.split("/")
            if key.startswith("/hanix/v1/installed/") and len(parts) == 5:
                try:
                    record = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    node_id = parts[4]
                    installed[node_id] = {
                        cast(str, item["instanceId"]): item
                        for item in cast(
                            list[dict[str, object]], record.get("applications", [])
                        )
                        if isinstance(item.get("instanceId"), str)
                    }
                continue
            if len(parts) < 6:
                continue
            node_id = parts[4]
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if key.endswith("/identity") and isinstance(record, dict):
                identities[node_id] = record
            elif "/session/" in key:
                sessions[node_id] = key.rsplit("/", 1)[1]
            elif key.endswith("/resources") and isinstance(record, dict):
                identities.setdefault(node_id, {})["resources"] = record
        for key, _ in self._client.get_prefix("/hanix/v1/maintenance/nodes/"):
            node_id = key.rsplit("/", 1)[-1]
            identities.setdefault(node_id, {})["maintenance"] = True
        now = time.time()
        for instance, application in applications.items():
            self._reconcile_application(
                instance,
                application,
                cast(str, desired["revision"]),
                identities,
                sessions,
                installed,
                nodes,
                now,
            )
        self._publish_routes(applications, nodes, now)
        for key, value in self._client.get_prefix("/hanix/v1/assignments/"):
            instance = key.rsplit("/", 1)[1]
            if instance not in applications:
                try:
                    assignment = json.loads(value)
                except json.JSONDecodeError:
                    continue
                if (
                    isinstance(assignment, dict)
                    and assignment.get("desiredState") != "revoking"
                ):
                    self._revoke(instance, value, assignment, "disabled", now)
        self._cleanup_removed_owners(applications, now)

    def _cleanup_removed_owners(
        self, applications: dict[str, dict[str, object]], now: float
    ) -> None:
        """Remove obsolete owner records only after exact release proof."""
        for key, raw in self._client.get_prefix("/hanix/v1/owners/"):
            instance = key.rsplit("/", 1)[-1]
            if (
                instance in applications
                or self._client.get(f"/hanix/v1/assignments/{instance}") is not None
            ):
                continue
            try:
                owner = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(owner, dict):
                continue
            node = owner.get("node_id")
            session = owner.get("session_id")
            generation = owner.get("generation")
            if (
                not isinstance(node, str)
                or not isinstance(session, str)
                or not isinstance(generation, int)
            ):
                continue
            proof_raw = self._client.get(f"/hanix/v1/nodes/{node}/apps/{instance}")
            if proof_raw is None:
                continue
            try:
                proof = json.loads(proof_raw)
            except json.JSONDecodeError:
                continue
            observed_at = proof.get("observedAt") if isinstance(proof, dict) else None
            if not (
                isinstance(proof, dict)
                and proof.get("released") is True
                and proof.get("ownerSessionId") == session
                and proof.get("generation") == generation
                and proof.get("sessionId") == session
                and isinstance(observed_at, (int, float))
                and now - observed_at <= self._interval * 3
            ):
                continue
            self._client.delete_owner_if_leader(key, raw, self._leader.session_id)

    def _publish_routes(
        self,
        applications: dict[str, dict[str, object]],
        records: tuple[tuple[str, bytes], ...],
        now: float,
    ) -> None:
        """Publish only fresh, ready owners whose desired contract serves a VIP."""
        decoded: dict[str, dict[str, object]] = {}
        for key, raw in records:
            try:
                value = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                decoded[key] = value
        routes = []
        for instance, app in applications.items():
            web = app.get("web")
            if (
                not isinstance(web, dict)
                or not web.get("enable")
                or not web.get("serveVip")
            ):
                continue
            domain = web.get("domain")
            port = app.get("port")
            assignment_raw = self._client.get(f"/hanix/v1/assignments/{instance}")
            if (
                not isinstance(domain, str)
                or not isinstance(port, int)
                or not assignment_raw
            ):
                continue
            try:
                assignment = json.loads(assignment_raw)
            except json.JSONDecodeError:
                continue
            if (
                not isinstance(assignment, dict)
                or assignment.get("desiredState") != "running"
            ):
                continue
            node = assignment.get("node_id")
            if not isinstance(node, str):
                continue
            observation = decoded.get(f"/hanix/v1/nodes/{node}/apps/{instance}")
            identity = decoded.get(f"/hanix/v1/nodes/{node}/identity")
            if not observation or not identity:
                continue
            observed_at = observation.get("observedAt")
            if not (
                observation.get("status") == "healthy"
                and observation.get("ready") is True
                and observation.get("sessionId") == assignment.get("session_id")
                and observation.get("generation") == assignment.get("generation")
                and observation.get("specDigest") == assignment.get("specDigest")
                and isinstance(observed_at, (int, float))
                and now - observed_at <= self._interval * 3
                and isinstance(assignment.get("expiresAt"), (int, float))
                and assignment["expiresAt"] > now
            ):
                continue
            address = identity.get("address")
            if not isinstance(address, str) or not address:
                continue
            routes.append(
                {
                    "instanceId": instance,
                    "domain": domain,
                    "port": port,
                    "protocol": "http",
                    "sso": app.get("sso", {}),
                    "nodeId": node,
                    "address": address,
                    "generation": assignment["generation"],
                    "specDigest": assignment["specDigest"],
                    "expiresAt": assignment["expiresAt"],
                }
            )
        payload = json.dumps({"observedAt": now, "routes": routes}, sort_keys=True)
        self._client.put("/hanix/v1/routes/current", payload, lease=self._leader.lease)

    def _reconcile_application(
        self,
        instance: str,
        app: dict[str, object],
        revision: str,
        identities: dict[str, dict[str, object]],
        sessions: dict[str, str],
        installed: dict[str, dict[str, dict[str, object]]],
        records: tuple[tuple[str, bytes], ...],
        now: float,
    ) -> None:
        """Retain healthy ownership or safely revoke and replace one instance."""
        key = f"/hanix/v1/assignments/{instance}"
        current_raw = self._client.get(key)
        owner_raw = self._client.get(f"/hanix/v1/owners/{instance}")
        current = (
            json.loads(current_raw)
            if current_raw
            else json.loads(owner_raw)
            if owner_raw
            else None
        )
        dependencies = cast(list[str], app.get("dependencies", []))
        missing = [
            dependency
            for dependency in dependencies
            if not self._dependency_ready(dependency, now)
        ]
        if missing:
            if isinstance(current, dict):
                if current.get("desiredState") != "revoking":
                    self._revoke(
                        instance, current_raw, current, "dependency unavailable", now
                    )
                elif self._release_proven(instance, current, records, now):
                    if current_raw is not None and not (
                        self._client.delete_assignment_if_leader(
                            key, current_raw, self._leader.session_id
                        )
                    ):
                        return
            self._client.put(
                f"/hanix/v1/apps/{instance}/status",
                json.dumps(
                    {
                        "state": "blocked",
                        "reason": "dependencies unavailable",
                        "dependencies": missing,
                        "observedAt": now,
                    },
                    sort_keys=True,
                ),
            )
            return
        if isinstance(current, dict):
            if current.get("desiredState") == "revoking":
                if not self._release_proven(instance, current, records, now):
                    return
                if current_raw is not None and not (
                    self._client.delete_assignment_if_leader(
                        key, current_raw, self._leader.session_id
                    )
                ):
                    return
                current_raw = None
            elif current.get("node_id") not in cast(
                list[object], app.get("eligibleNodes", [])
            ):
                self._revoke(
                    instance, current_raw, current, "node is no longer eligible", now
                )
                return
            elif (
                identities.get(cast(str, current.get("node_id")), {}).get("maintenance")
                is True
            ):
                self._revoke(instance, current_raw, current, "node draining", now)
                return
            elif current.get("specDigest") != app.get("specDigest"):
                self._revoke(
                    instance, current_raw, current, "application spec changed", now
                )
                return
            else:
                owner_state = self._assignment_state(instance, current, records, now)
                if owner_state == "starting":
                    startup_timeout = cast(int, current.get("startupTimeout", 30))
                    lease_duration = max(
                        self._interval * 3,
                        startup_timeout + self._interval * 2,
                    )
                    refreshed = {**current, "expiresAt": now + lease_duration}
                    if not self._replace_assignment(key, current_raw, refreshed):
                        return
                    self._client.put(
                        f"/hanix/v1/apps/{instance}/status",
                        json.dumps(
                            {
                                "state": "starting",
                                "nodeId": current.get("node_id"),
                                "generation": current.get("generation"),
                                "specDigest": current.get("specDigest"),
                                "observedAt": now,
                            },
                            sort_keys=True,
                        ),
                    )
                    return
                if owner_state == "healthy":
                    refreshed = {**current, "expiresAt": now + self._interval * 3}
                    self._replace_assignment(key, current_raw, refreshed)
                    self._client.put(
                        f"/hanix/v1/apps/{instance}/status",
                        json.dumps(
                            {
                                "state": "healthy",
                                "nodeId": current.get("node_id"),
                                "generation": current.get("generation"),
                                "specDigest": current.get("specDigest"),
                                "observedAt": now,
                            },
                            sort_keys=True,
                        ),
                    )
                    return
                self._record_failure(instance, current, records, now)
                self._revoke(instance, current_raw, current, "unhealthy", now)
                return
        generation = (
            int(current.get("generation", 0)) + 1 if isinstance(current, dict) else 1
        )
        eligible = cast(list[str], app.get("eligibleNodes", []))
        requirements = app.get("resources", {})
        if not isinstance(requirements, dict):
            requirements = {}
        candidates = self._rank_eligible_nodes(
            identities, sessions, records, requirements
        )
        digest = app.get("specDigest")
        installed_eligible = [
            node
            for node in eligible
            if isinstance(digest, str)
            and installed.get(node, {}).get(instance, {}).get("specDigest") == digest
        ]
        live_installed = [
            node
            for node in installed_eligible
            if node in sessions
            and identities.get(node, {}).get("role") == "slave"
            and identities.get(node, {}).get("maintenance") is not True
        ]
        eligible_installed = [
            node
            for node in candidates
            if node in eligible
            and isinstance(digest, str)
            and installed.get(node, {}).get(instance, {}).get("specDigest") == digest
        ]
        next_node = next(
            (
                node
                for node in eligible_installed
                if not self._failed_for_spec(instance, node, cast(str, digest), now)
            ),
            None,
        )
        if next_node is None:
            exhausted = bool(eligible_installed)
            self._client.put(
                f"/hanix/v1/apps/{instance}/status",
                json.dumps(
                    {
                        "state": "failed" if exhausted else "blocked",
                        "reason": (
                            "all eligible nodes failed; retry cooldown active"
                            if exhausted
                            else "insufficient resources on eligible nodes"
                            if live_installed
                            else "no live eligible installed node"
                        ),
                        "specDigest": digest,
                        "observedAt": now,
                    },
                    sort_keys=True,
                ),
            )
            return
        startup_timeout = cast(int, app.get("startupTimeout", 30))
        assignment = {
            "instance": instance,
            "node_id": next_node,
            "session_id": sessions[next_node],
            "generation": generation,
            "specDigest": digest,
            "desiredRevision": revision,
            "desiredState": "running",
            "issuedAt": now,
            "expiresAt": now
            + max(self._interval * 3, startup_timeout + self._interval * 2),
            "startupTimeout": startup_timeout,
            "unit": app.get("mainUnit"),
            "units": app.get("units", [app.get("mainUnit")]),
        }
        if not self._replace_assignment(key, current_raw, assignment):
            return
        self._client.put(
            f"/hanix/v1/apps/{instance}/status",
            json.dumps(
                {
                    "state": "starting",
                    "nodeId": next_node,
                    "generation": generation,
                    "specDigest": digest,
                    "observedAt": now,
                },
                sort_keys=True,
            ),
        )

    def _replace_assignment(
        self, key: str, expected: bytes | None, value: dict[str, object]
    ) -> bool:
        """CAS an assignment under the currently held controller lease."""
        return self._client.replace_assignment_if_leader(
            key,
            expected,
            json.dumps(value, sort_keys=True),
            f"/hanix/v1/owners/{value['instance']}",
            self._leader.session_id,
            self._leader.lease,
        )

    def _assignment_state(
        self,
        instance: str,
        assignment: dict[str, object],
        records: tuple[tuple[str, bytes], ...],
        now: float,
    ) -> str:
        """Classify one owner's fresh unit and readiness observation."""
        node = assignment.get("node_id")
        generation = assignment.get("generation")
        issued_at = assignment.get("issuedAt")
        timeout = assignment.get("startupTimeout", 30)
        expires = assignment.get("expiresAt")
        in_startup = (
            isinstance(expires, (int, float))
            and expires > now
            and isinstance(issued_at, (int, float))
            and isinstance(timeout, (int, float))
            and now - issued_at <= timeout + self._interval * 2
        )
        for key, raw in records:
            if key == f"/hanix/v1/nodes/{node}/apps/{instance}":
                try:
                    observation = json.loads(raw)
                except json.JSONDecodeError:
                    return "unhealthy"
                if not isinstance(observation, dict):
                    return "unhealthy"
                observed_at = observation.get("observedAt")
                fresh = (
                    isinstance(observed_at, (int, float))
                    and now - observed_at <= self._interval * 3
                    and isinstance(expires, (int, float))
                    and expires > now
                    and observation.get("sessionId") == assignment.get("session_id")
                    and observation.get("generation") == generation
                    and observation.get("specDigest") == assignment.get("specDigest")
                )
                if not fresh:
                    return "unhealthy"
                if (
                    observation.get("status") == "healthy"
                    and observation.get("ready") is True
                ):
                    return "healthy"
                if observation.get("status") == "starting" and in_startup:
                    return "starting"
                return "unhealthy"
        return "starting" if in_startup else "unhealthy"

    def _record_failure(
        self,
        instance: str,
        assignment: dict[str, object],
        records: tuple[tuple[str, bytes], ...],
        now: float,
    ) -> None:
        """Persist an observed failed owner so controller restarts retain retries."""
        node = assignment.get("node_id")
        if not isinstance(node, str):
            return
        previous = self._client.get(f"/hanix/v1/apps/{instance}/failures/{node}")
        attempts = 1
        if previous is not None:
            try:
                old_failure = json.loads(previous)
            except json.JSONDecodeError:
                old_failure = {}
            if isinstance(old_failure, dict) and old_failure.get(
                "specDigest"
            ) == assignment.get("specDigest"):
                attempts = int(old_failure.get("attempts", 0)) + 1
        for key, raw in records:
            if key == f"/hanix/v1/nodes/{node}/apps/{instance}":
                try:
                    observation = json.loads(raw)
                except json.JSONDecodeError:
                    return
                if (
                    isinstance(observation, dict)
                    and observation.get("status") == "failed"
                ):
                    self._client.put(
                        f"/hanix/v1/apps/{instance}/failures/{node}",
                        json.dumps(
                            {
                                "specDigest": assignment.get("specDigest"),
                                "generation": assignment.get("generation"),
                                "reason": observation.get(
                                    "result", "startup or health failed"
                                ),
                                "attempts": attempts,
                                "observedAt": now,
                                "retryAfter": now
                                + min(300, 30 * (2 ** (attempts - 1))),
                            },
                            sort_keys=True,
                        ),
                    )
                return

    def _release_proven(
        self,
        instance: str,
        assignment: dict[str, object],
        records: tuple[tuple[str, bytes], ...],
        now: float,
    ) -> bool:
        """Require fresh generation-bound stopped proof before failover."""
        node = assignment.get("node_id")
        if not isinstance(node, str):
            return False
        node_session = next(
            (session for key, session in self._session_records(records) if key == node),
            None,
        )
        proof = None
        for key, raw in records:
            if key == f"/hanix/v1/nodes/{node}/apps/{instance}":
                try:
                    proof = json.loads(raw)
                except json.JSONDecodeError:
                    return False
                break
        observed_at = proof.get("observedAt") if isinstance(proof, dict) else None
        generation_bound_release = (
            isinstance(proof, dict)
            and proof.get("released") is True
            and proof.get("ownerSessionId") == assignment.get("session_id")
            and proof.get("sessionId") in (assignment.get("session_id"), node_session)
            and proof.get("generation") == assignment.get("generation")
            and isinstance(observed_at, (int, float))
            and now - observed_at <= self._interval * 3
        )
        if generation_bound_release:
            return True
        if (
            not isinstance(proof, dict)
            or proof.get("fenced") is not True
            or proof.get("sessionId") != node_session
            or proof.get("specDigest") != assignment.get("specDigest")
            or not isinstance(observed_at, (int, float))
            or now - observed_at > self._interval * 3
        ):
            return False
        units = assignment.get("units")
        if not isinstance(units, list):
            units = [assignment.get("unit")]
        declared_units = [unit for unit in units if isinstance(unit, str) and unit]
        if not declared_units:
            return False
        for unit in declared_units:
            raw_unit_proof = next(
                (
                    raw
                    for key, raw in records
                    if key == f"/hanix/v1/nodes/{node}/units/{unit}"
                ),
                None,
            )
            try:
                unit_proof = json.loads(raw_unit_proof) if raw_unit_proof else None
            except json.JSONDecodeError:
                return False
            if not isinstance(unit_proof, dict):
                return False
            unit_observed = unit_proof.get("observedAt")
            if not (
                unit_proof.get("fenced") is True
                and unit_proof.get("activeState") in {"inactive", "dead", "failed"}
                and unit_proof.get("sessionId") == node_session
                and unit_proof.get("specDigest") == assignment.get("specDigest")
                and isinstance(unit_observed, (int, float))
                and now - unit_observed <= self._interval * 3
            ):
                return False
        return True

    def _session_records(
        self, records: tuple[tuple[str, bytes], ...]
    ) -> list[tuple[str, str]]:
        """Decode live node session keys for reboot fencing decisions."""
        return [
            (key.split("/")[4], key.rsplit("/", 1)[1])
            for key, _ in records
            if "/session/" in key
        ]

    def _revoke(
        self,
        instance: str,
        raw: bytes | None,
        assignment: dict[str, object],
        reason: str,
        now: float,
    ) -> None:
        """Expire an unhealthy owner and request its local agent to stop units."""
        revoked = {**assignment, "desiredState": "revoking", "expiresAt": now - 1}
        if self._replace_assignment(f"/hanix/v1/assignments/{instance}", raw, revoked):
            self._client.put(
                f"/hanix/v1/apps/{instance}/status",
                json.dumps(
                    {
                        "state": (
                            "unhealthy" if reason == "unhealthy" else "failing_over"
                        ),
                        "reason": reason,
                        "generation": assignment.get("generation"),
                        "observedAt": now,
                    },
                    sort_keys=True,
                ),
            )

    def _failed_for_spec(
        self, instance: str, node: str, digest: str, now: float
    ) -> bool:
        """Exclude a failed node until its bounded retry cooldown expires."""
        raw = self._client.get(f"/hanix/v1/apps/{instance}/failures/{node}")
        if raw is None:
            return False
        try:
            failure = json.loads(raw)
        except json.JSONDecodeError:
            return True
        return (
            isinstance(failure, dict)
            and failure.get("specDigest") == digest
            and isinstance(failure.get("retryAfter"), (int, float))
            and failure["retryAfter"] > now
        )

    def _dependency_ready(self, instance: str, now: float) -> bool:
        """Require fresh healthy state from every declared provider app."""
        raw = self._client.get(f"/hanix/v1/apps/{instance}/status")
        if raw is None:
            return False
        try:
            status = json.loads(raw)
        except json.JSONDecodeError:
            return False
        observed_at = status.get("observedAt") if isinstance(status, dict) else None
        return (
            isinstance(status, dict)
            and status.get("state") == "healthy"
            and isinstance(observed_at, (int, float))
            and now - observed_at <= self._interval * 3
        )

    def _rank_eligible_nodes(
        self,
        identities: dict[str, dict[str, object]],
        sessions: dict[str, str],
        records: tuple[tuple[str, bytes], ...],
        requirements: dict[str, object],
    ) -> list[str]:
        """Rank live slaves that satisfy declared CPU, memory, and disk needs."""
        cpu_required = requirements.get("cpuShares", 100)
        memory_required = requirements.get("memoryBytes", 0)
        disk_required = requirements.get("diskBytes", 0)
        if memory_required is None:
            memory_required = 0
        if disk_required is None:
            disk_required = 0
        if (
            not isinstance(cpu_required, int)
            or isinstance(cpu_required, bool)
            or cpu_required < 1
            or not isinstance(memory_required, int)
            or isinstance(memory_required, bool)
            or memory_required < 0
            or not isinstance(disk_required, int)
            or isinstance(disk_required, bool)
            or disk_required < 0
        ):
            return []
        resources: dict[str, dict[str, object]] = {}
        for key, raw in records:
            if "/resources" not in key:
                continue
            node_id = key.split("/")[4]
            try:
                resources[node_id] = json.loads(raw)
            except json.JSONDecodeError:
                continue
        ranked: list[tuple[int, int, int, str]] = []
        for node_id, identity in identities.items():
            resource = resources.get(node_id, {})
            memory = resource.get("memoryBytes")
            disk = resource.get("diskBytes")
            cpu_count = resource.get("cpuCount")
            cpu_percent = resource.get("cpuPercent")
            if (
                identity.get("role") != "slave"
                or identity.get("maintenance") is True
                or node_id not in sessions
                or not isinstance(memory, int)
                or not isinstance(disk, int)
                or not isinstance(cpu_count, int)
                or cpu_count < 1
                or not isinstance(cpu_percent, (int, float))
                or not math.isfinite(cpu_percent)
                or not 0 <= cpu_percent <= 100
            ):
                continue
            cpu_available = int(cpu_count * 1024 * max(0, 100 - cpu_percent) / 100)
            if (
                memory < memory_required
                or disk < disk_required
                or cpu_available < cpu_required
            ):
                continue
            ranked.append(
                (
                    memory - memory_required,
                    cpu_available - cpu_required,
                    disk - disk_required,
                    node_id,
                )
            )
        return [
            node_id
            for _, _, _, node_id in sorted(
                ranked, key=lambda item: (-item[0], -item[1], -item[2], item[3])
            )
        ]

    def _takeover_is_safe(self, node_id: str, unit: str) -> bool:
        """Permit takeover only after the previous unit reports stopped."""
        raw = self._client.get(f"/hanix/v1/nodes/{node_id}/units/{unit}")
        if raw is None:
            return False
        try:
            observation = json.loads(raw)
        except json.JSONDecodeError:
            return False
        return observation.get("activeState") == "inactive" and not observation.get(
            "ready", True
        )


def _arguments() -> argparse.Namespace:
    """Parse controller identity and etcd endpoint arguments."""
    parser = argparse.ArgumentParser(prog="hanix-controller")
    parser.add_argument("--controller-id", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--endpoint", action="append", default=["127.0.0.1"])
    parser.add_argument("--interval", type=float, default=10.0)
    return parser.parse_args()


def main() -> None:
    """Run the controller entrypoint."""
    ControllerDaemon(_arguments()).run()
