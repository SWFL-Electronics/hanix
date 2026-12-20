"""Executable controller leadership loop."""

import argparse
import json
import signal
from pathlib import Path
from threading import Event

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
            if not self._leader.acquire():
                raise RuntimeError("controller leadership is already held")
            self._publish_desired_manifest()
            while not self._stop.wait(self._interval):
                self._publish_portal_assignment()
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

    def _publish_portal_assignment(self) -> None:
        """Assign the portal to the first live slave session."""
        nodes = self._client.get_prefix("/hanix/v1/nodes/")
        identities: dict[str, dict[str, object]] = {}
        sessions: dict[str, str] = {}
        for key, raw in nodes:
            if key.endswith("/identity"):
                identities[key.split("/")[4]] = json.loads(raw)
            elif "/session/" in key:
                node_id = key.split("/")[4]
                sessions[node_id] = key.rsplit("/", 1)[1]
        eligible = self._rank_eligible_nodes(identities, sessions, nodes)
        if not eligible:
            return
        current_raw = self._client.get("/hanix/v1/assignments/hanix-portal")
        generation = 1
        if current_raw is not None:
            current = json.loads(current_raw)
            generation = int(current.get("generation", 0))
            previous_node = current.get("node_id")
            previous_unit = current.get("unit")
            next_node = eligible[0]
            if previous_node in eligible and current.get("session_id") == sessions.get(
                previous_node
            ):
                if isinstance(previous_unit, str) and self._unit_is_healthy(
                    previous_node, previous_unit
                ):
                    return
                # Keep the lease owner's assignment while its agent starts the
                # unit; readiness is reported on the next heartbeat. Evicting
                # immediately creates a start/stop oscillation every interval.
                return
                next_node = eligible[0]
            if (
                isinstance(previous_node, str)
                and isinstance(previous_unit, str)
                and previous_node != next_node
            ):
                if not self._takeover_is_safe(previous_node, previous_unit):
                    return
            generation += 1
        assignment = {
            "instance": "hanix-portal",
            "node_id": next_node,
            "session_id": sessions[next_node],
            "generation": generation,
            "unit": "hanix-portal.service",
        }
        self._client.put(
            "/hanix/v1/assignments/hanix-portal", json.dumps(assignment, sort_keys=True)
        )

    def _unit_is_healthy(self, node_id: str, unit: str) -> bool:
        """Return whether the assigned unit is actively ready on its owner."""
        raw = self._client.get(f"/hanix/v1/nodes/{node_id}/units/{unit}")
        if raw is None:
            return False
        try:
            observation = json.loads(raw)
        except json.JSONDecodeError:
            return False
        return observation.get("activeState") == "active" and bool(
            observation.get("ready")
        )

    def _rank_eligible_nodes(
        self,
        identities: dict[str, dict[str, object]],
        sessions: dict[str, str],
        records: tuple[tuple[str, bytes], ...],
    ) -> list[str]:
        """Rank live slaves by reported capacity and reject unknown capacity."""
        resources: dict[str, dict[str, object]] = {}
        for key, raw in records:
            if "/resources" not in key:
                continue
            node_id = key.split("/")[4]
            try:
                resources[node_id] = json.loads(raw)
            except json.JSONDecodeError:
                continue
        ranked: list[tuple[int, int, str]] = []
        for node_id, identity in identities.items():
            resource = resources.get(node_id, {})
            memory = resource.get("memoryBytes")
            disk = resource.get("diskBytes")
            if (
                identity.get("role") != "slave"
                or node_id not in sessions
                or not isinstance(memory, int)
                or not isinstance(disk, int)
            ):
                continue
            ranked.append((memory, disk, node_id))
        return [
            node_id
            for _, _, node_id in sorted(
                ranked, key=lambda item: (-item[0], -item[1], item[2])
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
