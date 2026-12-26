"""Native D-Bus systemd unit lifecycle boundary."""

from dataclasses import dataclass
from typing import Any, Protocol

from dbus_next.aio import MessageBus  # type: ignore[attr-defined]


class SystemdError(RuntimeError):
    """Identify an unavailable or unauthorized systemd operation."""


@dataclass(frozen=True)
class UnitState:
    """Capture systemd's active, substate, and result fields."""

    unit: str
    active: str
    substate: str
    result: str


class UnitBackend(Protocol):
    """Define the native unit operations used by the adapter."""

    async def state(self, unit: str) -> UnitState:
        """Read the current unit state."""

    async def start(self, unit: str) -> None:
        """Start one authorized unit."""

    async def reset_failed(self, unit: str) -> None:
        """Clear systemd failure state for one authorized recovery attempt."""

    async def stop(self, unit: str) -> None:
        """Stop one authorized unit."""


class SystemdAdapter:
    """Operate only on a declaratively supplied allowlist of systemd units."""

    def __init__(self, units: set[str], backend: UnitBackend) -> None:
        """Store the allowed unit names and injected D-Bus backend."""
        self._units = frozenset(units)
        self._backend = backend

    async def state(self, unit: str) -> UnitState:
        """Read one allowed unit's state through the native backend."""
        self._authorize(unit)
        return await self._backend.state(unit)

    async def start(self, unit: str) -> None:
        """Start one allowed unit and preserve systemd job semantics."""
        self._authorize(unit)
        await self._backend.start(unit)

    async def reset_failed(self, unit: str) -> None:
        """Clear failure state only for one declaratively authorized unit."""
        self._authorize(unit)
        await self._backend.reset_failed(unit)

    async def stop(self, unit: str) -> None:
        """Stop one allowed unit and preserve systemd job semantics."""
        self._authorize(unit)
        await self._backend.stop(unit)

    def _authorize(self, unit: str) -> None:
        """Reject arbitrary unit names before reaching D-Bus."""
        if unit not in self._units:
            raise SystemdError(f"unit is not declaratively authorized: {unit}")


class DbusSystemdBackend:
    """Adapt systemd's D-Bus manager and unit properties to UnitBackend."""

    def __init__(self, bus: MessageBus) -> None:
        """Store an injected native D-Bus connection."""
        self._bus = bus
        self._manager: Any = None

    async def connect(self) -> None:
        """Connect to the system bus and resolve systemd's manager interface."""
        await self._bus.connect()
        object_proxy = await self._bus.introspect(
            "org.freedesktop.systemd1", "/org/freedesktop/systemd1"
        )
        proxy = self._bus.get_proxy_object(
            "org.freedesktop.systemd1", "/org/freedesktop/systemd1", object_proxy
        )
        self._manager = proxy.get_interface("org.freedesktop.systemd1.Manager")

    async def state(self, unit: str) -> UnitState:
        """Read unit properties from systemd's D-Bus object."""
        manager = self._require_manager()
        try:
            path = await manager.call_get_unit(unit)
        except Exception:
            path = await manager.call_load_unit(unit)
        interface = await self._unit_interface(path)
        properties = await interface.call_get_all("org.freedesktop.systemd1.Unit")
        service_properties = await interface.call_get_all(
            "org.freedesktop.systemd1.Service"
        )
        return UnitState(
            unit,
            str(properties["ActiveState"].value),
            str(properties["SubState"].value),
            str(
                service_properties.get("Result").value
                if "Result" in service_properties
                else "unknown"
            ),
        )

    async def start(self, unit: str) -> None:
        """Request a systemd start job and wait for its D-Bus reply."""
        await self._require_manager().call_start_unit(unit, "replace")

    async def reset_failed(self, unit: str) -> None:
        """Clear systemd's failed state so an owned unit can be retried."""
        await self._require_manager().call_reset_failed_unit(unit)

    async def stop(self, unit: str) -> None:
        """Request a systemd stop job and wait for its D-Bus reply."""
        await self._require_manager().call_stop_unit(unit, "replace")

    async def _unit_interface(self, path: str) -> Any:
        """Resolve the properties interface for one systemd unit path."""
        introspection = await self._bus.introspect("org.freedesktop.systemd1", path)
        return self._bus.get_proxy_object(
            "org.freedesktop.systemd1", path, introspection
        ).get_interface("org.freedesktop.DBus.Properties")

    def _require_manager(self) -> Any:
        """Return the connected manager or fail before any operation."""
        if self._manager is None:
            raise SystemdError("D-Bus systemd backend is not connected")
        return self._manager
