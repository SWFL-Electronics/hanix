"""Executable node-agent heartbeat loop."""

import argparse
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import psutil  # type: ignore[import-untyped]

from hanix.agent import NodeHeartbeat, NodeRegistration
from hanix.etcd import EtcdClient, EtcdEndpoint
from hanix.manifest import InstalledManifestReader
from hanix.resource import ResourceObserver


class AgentDaemon:
    """Register one node and renew its lease until systemd stops the process."""

    def __init__(self, arguments: argparse.Namespace) -> None:
        """Build the etcd client and immutable node registration."""
        endpoints = tuple(EtcdEndpoint(item, 2379) for item in arguments.endpoint)
        self._client = EtcdClient(endpoints)
        self._heartbeat = NodeHeartbeat(
            self._client,
            NodeRegistration(
                arguments.node_id,
                arguments.hostname,
                arguments.role,
                tuple(arguments.group),
                arguments.boot_id,
            ),
        )
        self._interval = arguments.interval
        self._node_id = arguments.node_id
        self._hostname = arguments.hostname
        self._role = arguments.role
        self._boot_time = psutil.boot_time()
        self._address = arguments.address
        self._manifest_directory = Path("/etc/hanix")
        self._resources = ResourceObserver(lambda: shutil.disk_usage("/").free)
        self._session_id: str | None = None

    def run(self) -> None:
        """Connect, register, and renew the lease in a bounded loop."""
        self._client.connect()
        self._session_id = self._heartbeat.register()
        self._publish_installed_manifest()
        while True:
            self._publish_observations()
            self._apply_assignment()
            time.sleep(self._interval)
            self._heartbeat.heartbeat()

    def _publish_installed_manifest(self) -> None:
        """Publish this generation's installed specs separately from liveness."""
        manifest = InstalledManifestReader().read(
            self._manifest_directory, self._hostname, self._system_revision()
        )
        self._client.put(f"/hanix/v1/installed/{self._node_id}", manifest.serialize())

    def _apply_assignment(self) -> None:
        """Start the assigned local unit only when its node identity matches."""
        raw = self._client.get("/hanix/v1/assignments/hanix-portal")
        if raw is None:
            return
        assignment = json.loads(raw)
        if assignment.get("node_id") != self._node_id:
            self._stop_assigned_unit(assignment)
            return
        if assignment.get("session_id") != self._session_id:
            self._stop_assigned_unit(assignment)
            return
        subprocess.run(
            [
                "/run/wrappers/bin/sudo",
                "-n",
                "/run/current-system/sw/bin/systemctl",
                "start",
                assignment["unit"],
            ],
            check=True,
            timeout=10,
        )

    def _stop_assigned_unit(self, assignment: dict[str, object]) -> None:
        """Stop a local managed unit when this node lacks current ownership."""
        unit = assignment.get("unit")
        if not isinstance(unit, str) or not unit:
            return
        result = subprocess.run(
            [
                "/run/wrappers/bin/sudo",
                "-n",
                "/run/current-system/sw/bin/systemctl",
                "stop",
                unit,
            ],
            check=False,
            timeout=10,
        )
        if result.returncode not in (0, 5):
            raise subprocess.CalledProcessError(result.returncode, result.args)

    def _publish_observations(self) -> None:
        """Publish current resources and managed-unit state for scheduling."""
        snapshot = self._resources.observe()
        storage = self._storage_observation()
        memory = psutil.virtual_memory()
        self._client.put(
            f"/hanix/v1/nodes/{self._node_id}/resources",
            json.dumps(
                {
                    "memoryBytes": snapshot.memory_bytes,
                    "memoryTotalBytes": int(memory.total),
                    "cpuCount": psutil.cpu_count() or 0,
                    "cpuPercent": snapshot.cpu_percent,
                    "diskBytes": snapshot.disk_bytes,
                    "address": self._address,
                    "hostname": self._hostname,
                    "role": self._role,
                    "observedAt": snapshot.observed_at,
                    "observedAtIso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "uptimeSeconds": max(0, int(time.time() - self._boot_time)),
                    "storage": storage,
                    "os": self._operating_system(),
                    "systemRevision": self._system_revision(),
                    "network": self._network_observation(),
                    "pools": self._pool_observation(),
                },
                sort_keys=True,
            ),
        )
        try:
            state = subprocess.run(
                [
                    "/run/current-system/sw/bin/systemctl",
                    "is-active",
                    "hanix-portal.service",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            state = "unknown"
        ready = False
        try:
            with urllib.request.urlopen(
                "http://127.0.0.1:8080/health", timeout=2
            ) as response:
                ready = 200 <= response.status < 400
        except (OSError, urllib.error.URLError):
            pass
        self._client.put(
            f"/hanix/v1/nodes/{self._node_id}/units/hanix-portal.service",
            json.dumps({"activeState": state, "ready": ready}, sort_keys=True),
        )

    def _storage_observation(self) -> dict[str, object]:
        """Report the shared application mount without traversing its contents."""
        path = "/srv/hanix/apps"
        try:
            usage = shutil.disk_usage(path)
            mounted = os.path.ismount(path) or os.path.ismount("/srv/hanix")
            return {
                "path": path,
                "mountPoint": "/srv/hanix",
                "mounted": mounted,
                "freeBytes": usage.free,
                "totalBytes": usage.total,
            }
        except OSError:
            return {"path": path, "mounted": False}

    def _operating_system(self) -> str:
        """Read the sanitized operating-system name from the local release file."""
        try:
            for line in open("/etc/os-release", encoding="utf-8"):
                if line.startswith("PRETTY_NAME="):
                    return line.partition("=")[2].strip().strip('"')
        except OSError:
            pass
        return "unknown"

    def _system_revision(self) -> str:
        """Return only the active Nix system profile basename."""
        try:
            return os.path.basename(os.path.realpath("/run/current-system"))
        except OSError:
            return "unknown"

    def _network_observation(self) -> dict[str, object]:
        """Return interface addresses and monotonic byte counters."""
        interfaces = {}
        for name, addresses in psutil.net_if_addrs().items():
            interfaces[name] = [
                address.address for address in addresses if address.address
            ]
        counters = psutil.net_io_counters(pernic=True)
        return {
            "interfaces": interfaces,
            "bytesReceived": sum(item.bytes_recv for item in counters.values()),
            "bytesSent": sum(item.bytes_sent for item in counters.values()),
        }

    def _pool_observation(self) -> list[dict[str, object]]:
        """Read bounded ZFS pool capacity and health without mutating storage."""
        try:
            result = subprocess.run(
                [
                    "/run/wrappers/bin/sudo",
                    "-n",
                    "/run/current-system/sw/bin/zpool",
                    "list",
                    "-H",
                    "-p",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        pools = []
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) >= 11:
                pools.append(
                    {
                        "name": fields[0],
                        "sizeBytes": int(fields[1]),
                        "freeBytes": int(fields[2]),
                        "health": fields[9],
                    }
                )
        return pools


def _arguments() -> argparse.Namespace:
    """Parse the declarative node identity and etcd endpoints."""
    parser = argparse.ArgumentParser(prog="hanix-agent")
    parser.add_argument("--node-id", required=True)
    parser.add_argument("--hostname", required=True)
    parser.add_argument("--role", choices=("master", "slave"), required=True)
    parser.add_argument("--address", required=True)
    parser.add_argument("--group", action="append", default=[])
    parser.add_argument("--endpoint", action="append", default=["127.0.0.1"])
    parser.add_argument("--boot-id", default=socket.gethostname())
    parser.add_argument("--interval", type=float, default=10.0)
    return parser.parse_args()


def main() -> None:
    """Run the node agent entrypoint."""
    AgentDaemon(_arguments()).run()
