"""Executable node-agent heartbeat loop."""

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Literal, cast

import psutil  # type: ignore[import-untyped]
from dbus_next.aio import MessageBus  # type: ignore[attr-defined]
from dbus_next.constants import BusType
from etcd3.exceptions import ConnectionFailedError  # type: ignore[import-untyped]

from hanix.agent import NodeHeartbeat, NodeRegistration
from hanix.etcd import EtcdClient, EtcdEndpoint, EtcdError
from hanix.health import HealthPolicy, ReadinessChecker
from hanix.ingress import CaddyRouteRenderer
from hanix.manifest import InstalledManifestReader
from hanix.resource import ResourceObserver
from hanix.storage import MountIdentity, StorageMountVerifier
from hanix.systemd import DbusSystemdBackend, SystemdAdapter


class AgentDaemon:
    """Register one node and renew its lease until systemd stops the process."""

    _SESSION_TTL = 30
    _COORDINATION_GRACE = 25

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
                arguments.address,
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
        self._generations: dict[str, int] = {}
        self._started_at: dict[str, float] = {}
        self._requested: set[tuple[str, int, str]] = set()
        self._ready: set[str] = set()
        self._last_heartbeat = 0.0

    def run(self) -> None:
        """Connect, register, and renew the lease in a bounded loop."""
        try:
            self._client.connect()
            self._session_id = self._heartbeat.register(self._SESSION_TTL)
            self._last_heartbeat = time.monotonic()
            self._publish_installed_manifest()
            while True:
                try:
                    self._publish_observations()
                    asyncio.run(self._reconcile_applications())
                    self._sync_caddy_routes()
                    time.sleep(self._interval)
                    self._heartbeat.heartbeat()
                    self._last_heartbeat = time.monotonic()
                except (ConnectionFailedError, EtcdError):
                    while True:
                        if (
                            time.monotonic() - self._last_heartbeat
                            >= self._COORDINATION_GRACE
                        ):
                            raise
                        time.sleep(min(1, self._interval))
                        try:
                            self._heartbeat.heartbeat()
                        except (ConnectionFailedError, EtcdError):
                            continue
                        self._last_heartbeat = time.monotonic()
                        break
        except Exception:
            try:
                asyncio.run(self._stop_installed_applications())
                self._clear_caddy_routes()
            except Exception:
                pass
            raise

    async def _stop_installed_applications(self) -> None:
        """Stop managed workloads if coordination state cannot be refreshed."""
        manifest = InstalledManifestReader().read(
            self._manifest_directory, self._hostname, self._system_revision()
        )
        units = {
            unit
            for app in manifest.applications
            for unit in cast(list[str], app["units"])
        }
        bus = MessageBus(bus_type=BusType.SYSTEM)
        backend = DbusSystemdBackend(bus)
        await backend.connect()
        adapter = SystemdAdapter(units, backend)
        try:
            for unit in units:
                state = await adapter.state(unit)
                if state.active not in ("inactive", "dead"):
                    await adapter.stop(unit)
        finally:
            bus.disconnect()  # type: ignore[no-untyped-call]

    def _publish_installed_manifest(self) -> None:
        """Publish this generation's installed specs separately from liveness."""
        manifest = InstalledManifestReader().read(
            self._manifest_directory, self._hostname, self._system_revision()
        )
        self._client.put(f"/hanix/v1/installed/{self._node_id}", manifest.serialize())

    def _sync_caddy_routes(self) -> None:
        """Apply the controller's leased route projection to local Caddy."""
        raw = self._client.get("/hanix/v1/routes/current")
        try:
            routes = json.loads(raw) if raw else {"routes": []}
        except json.JSONDecodeError:
            return
        entries = routes.get("routes") if isinstance(routes, dict) else None
        if not isinstance(entries, list):
            return
        current = [
            entry
            for entry in entries
            if isinstance(entry, dict)
            and isinstance(entry.get("expiresAt"), (int, float))
            and entry["expiresAt"] > time.time()
        ]
        base = "http://127.0.0.1:2019"
        try:
            with urllib.request.urlopen(f"{base}/config/", timeout=2) as response:
                config = json.load(response)
            server = config["apps"]["http"]["servers"]["srv0"]
            existing = server.get("routes", [])
            if not isinstance(existing, list):
                return
            updated = CaddyRouteRenderer.render(current, existing)
            if updated == existing:
                return
            server["routes"] = updated
            request = urllib.request.Request(
                f"{base}/load",
                data=json.dumps(config).encode(),
                headers={"content-type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=2):
                return
        except (OSError, urllib.error.URLError, json.JSONDecodeError):
            return

    def _clear_caddy_routes(self) -> None:
        """Remove generated routes locally when etcd coordination is lost."""
        base = "http://127.0.0.1:2019"
        with urllib.request.urlopen(f"{base}/config/", timeout=2) as response:
            config = json.load(response)
        server = config["apps"]["http"]["servers"]["srv0"]
        existing = server.get("routes", [])
        if not isinstance(existing, list):
            return
        updated = CaddyRouteRenderer.render([], existing)
        if updated == existing:
            return
        server["routes"] = updated
        request = urllib.request.Request(
            f"{base}/load",
            data=json.dumps(config).encode(),
            headers={"content-type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=2):
            return

    async def _reconcile_applications(self) -> None:
        """Reconcile every installed application against its current assignment."""
        manifest = InstalledManifestReader().read(
            self._manifest_directory, self._hostname, self._system_revision()
        )
        applications = {
            cast(str, item["instanceId"]): item for item in manifest.applications
        }
        assignments = self._client.get_prefix("/hanix/v1/assignments/")
        active: dict[str, object] = {}
        for key, raw in assignments:
            try:
                active[key.rsplit("/", 1)[1]] = json.loads(raw)
            except (json.JSONDecodeError, IndexError):
                continue
        owners: dict[str, object] = {}
        for key, raw in self._client.get_prefix("/hanix/v1/owners/"):
            try:
                owners[key.rsplit("/", 1)[1]] = json.loads(raw)
            except (json.JSONDecodeError, IndexError):
                continue
        allowed = {
            unit
            for app in applications.values()
            for unit in cast(list[str], app["units"])
        }
        bus = MessageBus(bus_type=BusType.SYSTEM)
        backend = DbusSystemdBackend(bus)
        await backend.connect()
        adapter = SystemdAdapter(allowed, backend)
        try:
            for instance, app in applications.items():
                assignment = active.get(instance)
                if not isinstance(assignment, dict):
                    owner = owners.get(instance)
                    assignment = (
                        {**owner, "desiredState": "revoking"}
                        if isinstance(owner, dict)
                        and owner.get("node_id") == self._node_id
                        else {}
                    )
                assignment = cast(dict[str, Any], assignment)
                proof_digest = assignment.get("specDigest", app["specDigest"])
                owns = self._assignment_is_current(
                    assignment,
                    app,
                    self._generations.get(instance, 0),
                    time.time(),
                )
                if owns:
                    self._generations[instance] = assignment["generation"]
                    started_at = self._started_at.setdefault(instance, time.monotonic())
                else:
                    self._started_at.pop(instance, None)
                    self._requested = {
                        request for request in self._requested if request[0] != instance
                    }
                    started_at = time.monotonic()
                unit_ready: list[bool] = []
                unit_released: list[bool] = []
                unit_fenced: list[bool] = []
                unit_failed: list[bool] = []
                for unit in cast(list[str], app["units"]):
                    try:
                        state = await adapter.state(unit)
                        generation = assignment.get("generation", 0)
                        request = (instance, generation, unit)
                        if owns:
                            if request not in self._requested:
                                if state.active == "failed":
                                    await adapter.reset_failed(unit)
                                    state = await adapter.state(unit)
                            if request not in self._requested and state.active not in (
                                "active",
                                "failed",
                            ):
                                await adapter.start(unit)
                                self._requested.add(request)
                                state = await adapter.state(unit)
                        elif not owns and state.active not in ("inactive", "dead"):
                            await adapter.stop(unit)
                            state = await adapter.state(unit)
                        policy = HealthPolicy(
                            cast(
                                Literal["systemd", "tcp", "http"],
                                app.get("readiness", "systemd"),
                            )
                        )
                        port = app.get("port")
                        is_main = unit == app.get("mainUnit")
                        ready = (
                            owns
                            and state.active == "active"
                            and (
                                not is_main
                                or ReadinessChecker(policy).check(
                                    host=cast(
                                        str,
                                        app.get("readinessHost", "127.0.0.1"),
                                    ),
                                    port=cast(int | None, port),
                                    path=cast(str, app.get("readinessPath", "/health")),
                                )
                            )
                        )
                        timed_out = (
                            owns
                            and time.monotonic() - started_at
                            >= cast(int, app.get("startupTimeout", 30))
                            and not ready
                        )
                        unit_ready.append(ready)
                        unit_released.append(
                            not owns and state.active in {"inactive", "dead", "failed"}
                        )
                        unit_fenced.append(
                            not owns and state.active in {"inactive", "dead", "failed"}
                        )
                        unit_failed.append(
                            state.active == "failed"
                            or state.result not in ("success", "unknown", "")
                            or timed_out
                        )
                        observation = {
                            "activeState": state.active,
                            "subState": state.substate,
                            "result": state.result,
                            "ready": ready,
                            "status": self._unit_status(
                                owns,
                                state.active,
                                ready,
                                timed_out,
                                instance in self._ready,
                            ),
                            "observedAt": time.time(),
                            "sessionId": self._session_id,
                            "ownerSessionId": assignment.get("session_id"),
                            "generation": assignment.get(
                                "generation", self._generations.get(instance)
                            ),
                            "released": not owns and state.active == "inactive",
                            "fenced": not owns
                            and state.active in {"inactive", "dead", "failed"},
                            "specDigest": proof_digest,
                        }
                    except Exception as error:
                        unit_ready.append(False)
                        unit_released.append(False)
                        unit_fenced.append(False)
                        unit_failed.append(True)
                        observation = {
                            "activeState": "unknown",
                            "subState": "unknown",
                            "result": type(error).__name__,
                            "ready": False,
                            "status": "failed" if owns else "stopped",
                            "observedAt": time.time(),
                            "sessionId": self._session_id,
                            "ownerSessionId": assignment.get("session_id"),
                            "generation": assignment.get(
                                "generation", self._generations.get(instance)
                            ),
                            "released": not owns,
                            "fenced": False,
                            "specDigest": proof_digest,
                        }
                    self._client.put(
                        f"/hanix/v1/nodes/{self._node_id}/units/{unit}",
                        json.dumps(observation, sort_keys=True),
                    )
                ready = bool(unit_ready) and all(unit_ready)
                failed = any(unit_failed)
                unhealthy = instance in self._ready and not ready
                if ready:
                    self._ready.add(instance)
                else:
                    self._ready.discard(instance)
                if ready or failed or not owns:
                    self._started_at.pop(instance, None)
                self._client.put(
                    f"/hanix/v1/nodes/{self._node_id}/apps/{instance}",
                    json.dumps(
                        {
                            "status": "healthy"
                            if ready
                            else "failed"
                            if owns and failed
                            else "unhealthy"
                            if owns and unhealthy
                            else "starting"
                            if owns
                            else "stopped",
                            "ready": ready,
                            "observedAt": time.time(),
                            "sessionId": self._session_id,
                            "ownerSessionId": assignment.get("session_id"),
                            "generation": assignment.get(
                                "generation", self._generations.get(instance)
                            ),
                            "released": not owns
                            and bool(unit_released)
                            and all(unit_released),
                            "fenced": not owns
                            and bool(unit_fenced)
                            and all(unit_fenced),
                            "specDigest": proof_digest,
                        },
                        sort_keys=True,
                    ),
                )
        finally:
            bus.disconnect()  # type: ignore[no-untyped-call]

    def _assignment_is_current(
        self,
        assignment: dict[str, Any],
        application: dict[str, object],
        minimum_generation: int,
        now: float,
    ) -> bool:
        """Require current identity, generation, spec, expiry, and storage."""
        generation = assignment.get("generation")
        expiry = assignment.get("expiresAt")
        return (
            assignment.get("desiredState") == "running"
            and assignment.get("node_id") == self._node_id
            and assignment.get("session_id") == self._session_id
            and assignment.get("specDigest") == application.get("specDigest")
            and isinstance(generation, int)
            and generation >= minimum_generation
            and isinstance(expiry, (int, float))
            and expiry > now
            and self._storage_available(application)
        )

    def _storage_available(self, application: dict[str, object]) -> bool:
        """Require declared shared paths before starting storage-backed apps."""
        if not application.get("storageRequired") and not application.get("storage"):
            return True
        paths = application.get("storage")
        if not isinstance(paths, list) or any(
            not isinstance(path, str) for path in paths
        ):
            return False
        try:
            records = json.loads(
                Path("/etc/hanix/storage-mounts.json").read_text(encoding="utf-8")
            )
            if not isinstance(records, list):
                return False
            expected = tuple(
                MountIdentity(
                    mount_path=record["mountPath"],
                    source=record["source"],
                    filesystem=record["filesystem"],
                )
                for record in records
                if isinstance(record, dict)
            )
            observed = StorageMountVerifier().parse_mountinfo(
                Path("/proc/self/mountinfo").read_text(encoding="utf-8")
            )
        except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
            return False
        return StorageMountVerifier().verify(tuple(paths), expected, observed)

    def _unit_status(
        self,
        owns: bool,
        state: str,
        ready: bool,
        timed_out: bool,
        was_ready: bool = False,
    ) -> str:
        """Classify an observed unit without treating missing state as healthy."""
        if ready:
            return "healthy"
        if not owns:
            return "stopped"
        if state == "failed" or timed_out:
            return "failed"
        return "unhealthy" if was_ready and state == "active" else "starting"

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
