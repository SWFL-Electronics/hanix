"""Pure source-tree discovery for fleet node descriptors."""

import hashlib
import ipaddress
import json
import re
import shutil
from pathlib import Path
from typing import Any


class FleetDiscoveryError(ValueError):
    """Describe an invalid or ambiguous fleet node source tree."""


class NodeDiscovery:
    """Discovers safe, deterministic node configuration directories."""

    _name_pattern = re.compile(r"^[a-z][a-z0-9-]*[a-z0-9]$|^[a-z]$")

    def discover(self, directory: Path) -> tuple[str, ...]:
        """Return node names whose directories contain configuration.nix."""
        if not directory.is_dir():
            raise FleetDiscoveryError(f"node directory is missing: {directory}")
        names: list[str] = []
        for path in sorted(directory.iterdir(), key=lambda item: item.name):
            if path.is_symlink():
                raise FleetDiscoveryError(f"invalid node entry: {path}")
            if path.name == "README.md" and path.is_file():
                continue
            if not path.is_dir():
                raise FleetDiscoveryError(f"invalid node entry: {path}")
            name = path.name
            if not self._name_pattern.fullmatch(name):
                raise FleetDiscoveryError(f"invalid node identifier: {name}")
            declaration = path / "configuration.nix"
            if declaration.is_symlink() or not declaration.is_file():
                raise FleetDiscoveryError(
                    f"node directory lacks configuration.nix: {path}"
                )
            names.append(name)
        return tuple(names)


class TemplateInitializer:
    """Exports the private fleet template into an administrator destination."""

    def __init__(self, source: Path) -> None:
        """Store the read-only template source directory."""
        self._source = source

    def initialize(self, destination: Path, dry_run: bool = False) -> tuple[Path, ...]:
        """Copy the template into an empty destination or report planned files."""
        if destination.exists() and not destination.is_dir():
            raise FleetDiscoveryError(f"destination is not a directory: {destination}")
        if destination.is_dir() and any(
            path.name != ".git" for path in destination.iterdir()
        ):
            raise FleetDiscoveryError(
                f"refusing to overwrite non-empty directory: {destination}"
            )
        files = tuple(
            sorted(
                path.relative_to(self._source)
                for path in self._source.rglob("*")
                if path.is_file() and ".git" not in path.relative_to(self._source).parts
            )
        )
        if not dry_run:
            destination.mkdir(parents=True, exist_ok=True)
            for relative in files:
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self._source / relative, target)
        return files


class FleetHydrator:
    """Write one reviewed node declaration from transient enrollment facts."""

    def hydrate(self, destination: Path, facts_file: Path) -> Path:
        """Create or idempotently replace a hostname-selected native declaration."""
        facts = self._read_facts(facts_file)
        hostname = self._required(facts, "hostname")
        role = self._required(facts, "role")
        if role not in {"master", "slave"}:
            raise FleetDiscoveryError("role must be master or slave")
        if not re.fullmatch(r"[a-z][a-z0-9-]*[a-z0-9]$|[a-z]", hostname):
            raise FleetDiscoveryError("hostname is not a safe node identifier")
        groups = facts.get("groups", [])
        if not isinstance(groups, list) or any(
            not isinstance(item, str)
            or not NodeDiscovery._name_pattern.fullmatch(item)
            or item in {"common", "masters", "slaves"}
            for item in groups
        ):
            raise FleetDiscoveryError("groups must be a list of names")
        if len(groups) != len(set(groups)):
            raise FleetDiscoveryError("groups must not contain duplicates")
        address = self._ip(facts, "address")
        interface = self._required(facts, "interface")
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", interface):
            raise FleetDiscoveryError("interface is not a valid Linux device name")
        gateway = self._ip(facts, "gateway")
        vip = self._ip(facts, "vip")
        for field in ("gateway", "vip", "disk", "admin_key"):
            self._required(facts, field)
        host_id = (
            facts.get("host_id")
            or hashlib.sha256(
                f"{hostname}|{address}|{facts['disk']}".encode(), usedforsecurity=False
            ).hexdigest()[:8]
        )
        if not re.fullmatch(r"[0-9a-fA-F]{8}", host_id):
            raise FleetDiscoveryError("host_id must be eight hexadecimal characters")
        dns = facts.get("dns")
        if not isinstance(dns, list) or not dns:
            raise FleetDiscoveryError("dns must be a non-empty list")
        dns_servers = [self._ip_value(item, "dns") for item in dns]
        vip_peers = facts.get("vip_peers", [])
        if not isinstance(vip_peers, list):
            raise FleetDiscoveryError("vip_peers must be a list of IP addresses")
        peers = [self._ip_value(item, "vip_peers") for item in vip_peers]
        if role == "slave" and not peers:
            raise FleetDiscoveryError("slave hydration requires at least one vip_peer")
        node_recipient = self._recipient(facts, "node_age_recipient")
        recovery_recipient = self._recipient(facts, "recovery_age_recipient")
        declaration = destination / "nodes" / hostname / "configuration.nix"
        role_group = "masters" if role == "master" else "slaves"
        for group in ("common", role_group, *groups):
            group_file = destination / "groups" / group / "configuration.nix"
            if group_file.is_symlink() or not group_file.is_file():
                raise FleetDiscoveryError(f"fleet group is missing: {group}")
        declaration.parent.mkdir(parents=True, exist_ok=True)
        if declaration.exists():
            existing = declaration.read_text(encoding="utf-8")
            if f'networking.hostName = "{hostname}"' not in existing:
                raise FleetDiscoveryError(
                    f"existing declaration conflicts with {hostname}"
                )
        custom_imports = "\n".join(
            f"    ../../groups/{group}/configuration.nix" for group in groups
        )
        imports = (
            "    ../../groups/common/configuration.nix\n"
            f"    ../../groups/{role_group}/configuration.nix"
        )
        if custom_imports:
            imports += f"\n{custom_imports}"
        admin_key = self._required(facts, "admin_key")
        if "\n" in admin_key or not admin_key.startswith(
            ("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-")
        ):
            raise FleetDiscoveryError("admin_key must be one SSH public key")
        text = (
            "{ ... }:\n\n{\n"
            f"  imports = [\n{imports}\n  ];\n\n"
            f"  networking.hostName = {json.dumps(hostname)};\n"
            f"  services.hanix.fleet.address = {json.dumps(address)};\n"
            f"  services.hanix.fleet.interface = {json.dumps(interface)};\n"
            f"  services.hanix.fleet.vip = {json.dumps(vip)};\n"
            f"  services.hanix.fleet.vipPeers = {self._nix_list(peers)};\n"
            f"  networking.hostId = {json.dumps(host_id)};\n"
            '  fileSystems."/" = { device = "zroot/root"; fsType = "zfs"; };\n'
            f"  boot.loader.grub.devices = [ {json.dumps(facts['disk'])} ];\n"
            f"  networking.defaultGateway = {{ address = {json.dumps(gateway)}; "
            f"interface = {json.dumps(interface)}; }};\n"
            f"  networking.nameservers = {self._nix_list(dns_servers)};\n"
            '  networking.useDHCP = false;\n'
            '  users.users.moss = { isNormalUser = true; extraGroups = [ "wheel" ]; '
            f"openssh.authorizedKeys.keys = [ {json.dumps(admin_key)} ]; }};\n"
            '  security.sudo.wheelNeedsPassword = false;\n'
            f"  networking.interfaces.{json.dumps(interface)}.ipv4.addresses = [\n"
            f"    {{ address = {json.dumps(address)}; "
            f"prefixLength = {self._prefix(facts)}; }}\n"
            "  ];\n"
            "}\n"
        )
        declaration.write_text(text, encoding="utf-8")
        self._update_sops_policy(destination, node_recipient, recovery_recipient)
        return declaration

    def _nix_list(self, values: list[str]) -> str:
        """Render string values as a native Nix list."""
        return "[ " + " ".join(json.dumps(value) for value in values) + " ]"

    def _update_sops_policy(self, destination: Path, node: str, recovery: str) -> None:
        """Maintain a deduplicated node-plus-recovery recipient policy."""
        policy = destination / ".sops.yaml"
        recipients: list[str] = []
        if policy.exists():
            for line in policy.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("age:"):
                    recipients.extend(
                        item.strip() for item in line.split(":", 1)[1].split(",")
                    )
        for recipient in (node, recovery):
            if recipient not in recipients:
                recipients.append(recipient)
        policy.write_text(
            "creation_rules:\n"
            "  - path_regex: secrets/.*\\.yaml$\n"
            f"    age: {','.join(recipients)}\n",
            encoding="utf-8",
        )

    def _read_facts(self, source: Path) -> dict[str, Any]:
        """Read transient JSON facts without creating a second inventory."""
        try:
            value = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise FleetDiscoveryError("facts file is not valid JSON") from error
        if not isinstance(value, dict):
            raise FleetDiscoveryError("facts must be a JSON object")
        return value

    def _required(self, facts: dict[str, Any], name: str) -> str:
        """Return a required string fact and reject empty values."""
        value = facts.get(name)
        if not isinstance(value, str) or not value:
            raise FleetDiscoveryError(f"missing string fact: {name}")
        return value

    def _prefix(self, facts: dict[str, Any]) -> int:
        """Return the validated CIDR prefix from transient facts."""
        value = facts.get("prefix_length")
        if not isinstance(value, int) or not 1 <= value <= 32:
            raise FleetDiscoveryError("prefix_length must be between 1 and 32")
        return value

    def _ip(self, facts: dict[str, Any], name: str) -> str:
        """Return one validated IP address fact."""
        return self._ip_value(self._required(facts, name), name)

    def _ip_value(self, value: object, name: str) -> str:
        """Reject non-string or malformed network address values."""
        if not isinstance(value, str):
            raise FleetDiscoveryError(f"{name} must contain IP addresses")
        try:
            ipaddress.ip_address(value)
        except ValueError as error:
            raise FleetDiscoveryError(
                f"{name} contains an invalid IP address"
            ) from error
        return value

    def _recipient(self, facts: dict[str, Any], name: str) -> str:
        """Return a valid public age recipient for generated SOPS policy."""
        value = self._required(facts, name)
        if not re.fullmatch(r"age1[a-z0-9]{20,}", value):
            raise FleetDiscoveryError(f"{name} must be an age public recipient")
        return value
