"""Tests for safe deterministic fleet source discovery."""

import hashlib
from pathlib import Path

import pytest

from hanix.fleet import (
    FleetDiscoveryError,
    FleetHydrator,
    NodeDiscovery,
    TemplateInitializer,
)


class TestNodeDiscovery:
    """Checks canonical node-directory discovery and rejection."""

    def test_discovers_sorted_configured_nodes(self, tmp_path: Path) -> None:
        """Return valid node directories with configuration.nix in order."""
        for name in ("zeta", "alpha"):
            declaration = tmp_path / name / "configuration.nix"
            declaration.parent.mkdir()
            declaration.touch()
        (tmp_path / "README.md").touch()
        assert NodeDiscovery().discover(tmp_path) == ("alpha", "zeta")

    def test_rejects_invalid_names(self, tmp_path: Path) -> None:
        """Reject names that cannot safely become configuration identifiers."""
        (tmp_path / "bad_name").mkdir()
        (tmp_path / "bad_name" / "configuration.nix").touch()
        with pytest.raises(FleetDiscoveryError):
            NodeDiscovery().discover(tmp_path)

    def test_rejects_incomplete_node_directories(self, tmp_path: Path) -> None:
        """Reject node directories without their canonical Nix file."""
        (tmp_path / "node-a").mkdir()
        with pytest.raises(FleetDiscoveryError, match="lacks configuration.nix"):
            NodeDiscovery().discover(tmp_path)


class TestTemplateInitializer:
    """Checks safe template export behavior."""

    def test_exports_to_empty_directory(self, tmp_path: Path) -> None:
        """Copy the template into a new destination."""
        source = tmp_path / "source"
        source.mkdir()
        (source / "flake.nix").write_text("template")
        destination = tmp_path / "fleet"
        files = TemplateInitializer(source).initialize(destination)
        assert files == (Path("flake.nix"),)
        assert (destination / "flake.nix").read_text() == "template"

    def test_refuses_non_empty_directory(self, tmp_path: Path) -> None:
        """Refuse to overwrite administrator files."""
        source = tmp_path / "source"
        source.mkdir()
        (source / "flake.nix").touch()
        destination = tmp_path / "fleet"
        destination.mkdir()
        (destination / "keep").touch()
        with pytest.raises(FleetDiscoveryError):
            TemplateInitializer(source).initialize(destination)

    def test_dry_run_does_not_write(self, tmp_path: Path) -> None:
        """Report planned files without creating the destination."""
        source = tmp_path / "source"
        source.mkdir()
        (source / "flake.nix").touch()
        destination = tmp_path / "fleet"
        assert TemplateInitializer(source).initialize(destination, dry_run=True)
        assert not destination.exists()


class TestFleetHydrator:
    """Check native node generation and secret redaction."""

    def _prepare_groups(self, destination: Path) -> Path:
        """Create the canonical role groups used by hydration fixtures."""
        for group in ("common", "masters", "slaves", "workload"):
            declaration = destination / "groups" / group / "configuration.nix"
            declaration.parent.mkdir(parents=True, exist_ok=True)
            declaration.touch()
        return destination

    def test_writes_node_declaration_without_private_key(self, tmp_path: Path) -> None:
        """Write all public facts while excluding bootstrap credentials."""
        facts = tmp_path / "facts.json"
        facts.write_text(
            '{"hostname":"master-01","role":"master","groups":["workload"],"address":"192.0.2.10",'
            '"prefix_length":24,"interface":"eth0","gateway":"192.0.2.1",'
            '"dns":["192.0.2.1"],"vip":"192.0.2.20","disk":"disk-a",'
            '"host_id":"deadbeef","admin_key":"ssh-ed25519 AAAA",'
            '"node_age_recipient":"age1aaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
            '"recovery_age_recipient":"age1bbbbbbbbbbbbbbbbbbbbbbbbbbbb"}'
        )
        destination = self._prepare_groups(tmp_path / "fleet")
        declaration = FleetHydrator().hydrate(destination, facts)
        content = declaration.read_text()
        assert 'networking.hostName = "master-01"' in content
        assert 'services.hanix.fleet.address = "192.0.2.10"' in content
        assert (
            'networking.defaultGateway = { address = "192.0.2.1"; interface = "eth0"; }'
            in content
        )
        assert 'networking.nameservers = [ "192.0.2.1" ]' in content
        assert 'services.hanix.fleet.vip = "192.0.2.20"' in content
        assert "networking.useDHCP = false" in content
        assert "../../groups/workload/configuration.nix" in content
        assert "admin_key" not in content
        assert "ssh-ed25519 AAAA" in content
        assert (
            "age1aaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            in (destination / ".sops.yaml").read_text()
        )
        assert (
            "age1bbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            in (destination / ".sops.yaml").read_text()
        )
        assert not (declaration.parent / "node-facts.json").exists()

    def test_writes_multiple_dns_servers_and_vip_peers_as_nix_lists(
        self, tmp_path: Path
    ) -> None:
        """Preserve every DNS server and VIP peer in generated node Nix."""
        facts = tmp_path / "facts.json"
        facts.write_text(
            '{"hostname":"slave-01","role":"slave","groups":["workload"],'
            '"address":"192.0.2.11","prefix_length":24,"interface":"eth0",'
            '"gateway":"192.0.2.1","dns":["192.0.2.1","192.0.2.2"],'
            '"vip":"192.0.2.20","vip_peers":["192.0.2.12","192.0.2.13"],'
            '"disk":"disk-b","admin_key":"ssh-ed25519 AAAA",'
            '"node_age_recipient":"age1aaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
            '"recovery_age_recipient":"age1bbbbbbbbbbbbbbbbbbbbbbbbbbbb"}'
        )
        destination = self._prepare_groups(tmp_path / "fleet")
        declaration = FleetHydrator().hydrate(destination, facts)
        content = declaration.read_text()
        assert 'networking.nameservers = [ "192.0.2.1" "192.0.2.2" ]' in content
        assert (
            'services.hanix.fleet.vipPeers = [ "192.0.2.12" "192.0.2.13" ]' in content
        )
        assert "../../groups/common/configuration.nix" in content
        assert "../../groups/slaves/configuration.nix" in content
        assert "../../groups/workload/configuration.nix" in content
        assert 'fileSystems."/" = { device = "zroot/root"; fsType = "zfs"; }' in content

    def test_requires_bootstrap_facts(self, tmp_path: Path) -> None:
        """Reject incomplete enrollment input before writing a node."""
        facts = tmp_path / "facts.json"
        facts.write_text('{"hostname":"slave-01","role":"slave"}')
        destination = self._prepare_groups(tmp_path / "fleet")
        with pytest.raises(FleetDiscoveryError, match="missing string fact: address"):
            FleetHydrator().hydrate(destination, facts)

    def test_generates_host_id_and_rejects_conflicting_replacement(
        self, tmp_path: Path
    ) -> None:
        """Derive a stable identity and refuse a mismatched existing node."""
        facts = tmp_path / "facts.json"
        facts.write_text(
            '{"hostname":"slave-01","role":"slave","groups":[],"address":"192.0.2.11",'
            '"prefix_length":24,"interface":"eth0","gateway":"192.0.2.1",'
            '"dns":["192.0.2.1"],"vip":"192.0.2.20",'
            '"vip_peers":["192.0.2.12"],"disk":"disk-b",'
            '"admin_key":"ssh-ed25519 AAAA",'
            '"node_age_recipient":"age1aaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
            '"recovery_age_recipient":"age1bbbbbbbbbbbbbbbbbbbbbbbbbbbb"}'
        )
        destination = tmp_path / "fleet"
        self._prepare_groups(destination)
        declaration = FleetHydrator().hydrate(destination, facts)
        host_id = hashlib.sha256(
            b"slave-01|192.0.2.11|disk-b", usedforsecurity=False
        ).hexdigest()[:8]
        assert f'networking.hostId = "{host_id}"' in declaration.read_text()
        declaration.write_text('networking.hostName = "other";')
        with pytest.raises(FleetDiscoveryError, match="conflicts"):
            FleetHydrator().hydrate(destination, facts)

    def test_rejects_path_escaping_groups(self, tmp_path: Path) -> None:
        """Reject custom group names that can escape the groups directory."""
        facts = tmp_path / "facts.json"
        facts.write_text(
            '{"hostname":"slave-01","role":"slave","groups":["../outside"]}'
        )
        destination = self._prepare_groups(tmp_path / "fleet")
        with pytest.raises(FleetDiscoveryError, match="groups must be a list"):
            FleetHydrator().hydrate(destination, facts)
