"""Tests for immutable remote prebuild planning."""

import pytest

from hanix.deployment import (
    ActivationManager,
    ActivationRequest,
    PrebuildError,
    PrebuildRequest,
    RemotePrebuilder,
    RemoteSourceRequest,
    RemoteSourceResolver,
    RevisionError,
    RevisionRequest,
    RevisionResolver,
    StageBuilder,
    StageRequest,
)


class FakeBuildRunner:
    """Return deterministic Nix command output and retain invoked arguments."""

    def __init__(self) -> None:
        """Initialize command capture for one test."""
        self.calls: list[tuple[str, ...]] = []

    def run(self, arguments: tuple[str, ...]) -> str:
        """Return staged path or path metadata for a known command."""
        self.calls.append(arguments)
        if arguments[1] == "flake":
            return '{"locked":{"rev":"' + "a" * 40 + '"}}'
        if arguments[1] == "build":
            return "/nix/store/abc-system\n"
        return '[{"path":"/nix/store/abc-system","narHash":"sha256-test"}]'


class TestRemotePrebuilder:
    """Check exact revision pinning and safe rejection behavior."""

    def test_builds_revision_pinned_system_without_lock_writes(self) -> None:
        """Build the requested target and return its closure identity."""
        runner = FakeBuildRunner()
        result = RemotePrebuilder(runner).build(
            PrebuildRequest(
                "https://github.example/fleet.git",
                "a" * 40,
                "node-one",
            )
        )
        assert "?rev=" + "a" * 40 in result.flake_reference
        assert result.closure_identity == "sha256-test"
        assert "--no-write-lock-file" in runner.calls[0]
        assert "--no-update-lock-file" in runner.calls[0]

    def test_rejects_mutable_or_local_source(self) -> None:
        """Reject branch names and local fleet paths before invoking Nix."""
        runner = FakeBuildRunner()
        with pytest.raises(PrebuildError):
            RemotePrebuilder(runner).build(
                PrebuildRequest("file:///tmp/fleet", "main", "node-one")
            )
        assert not runner.calls


class TestRemoteSourceResolver:
    """Check checkout-free immutable source resolution."""

    def test_fetches_metadata_without_checkout_or_secret_output(self) -> None:
        """Resolve a pinned source using only the Nix metadata boundary."""
        runner = FakeBuildRunner()
        result = RemoteSourceResolver(runner).resolve(
            RemoteSourceRequest(
                "https://github.example/fleet.git",
                "a" * 40,
                "node-one",
                "/run/secrets/fleet-read",
            )
        )
        assert "?rev=" + "a" * 40 in result.flake_reference
        assert "/run/secrets/fleet-read" not in result.metadata
        assert runner.calls[0][:4] == ("nix", "flake", "metadata", "--json")

    def test_rejects_mutable_source_and_store_credentials(self) -> None:
        """Reject a branch, local source, or credential path in the store."""
        runner = FakeBuildRunner()
        for request in (
            RemoteSourceRequest("file:///tmp/fleet", "a" * 40, "node-one"),
            RemoteSourceRequest("https://example/fleet", "main", "node-one"),
            RemoteSourceRequest(
                "https://example/fleet", "a" * 40, "node-one", "/nix/store/secret"
            ),
        ):
            with pytest.raises(PrebuildError):
                RemoteSourceResolver(runner).resolve(request)
        assert not runner.calls


class TestRevisionResolver:
    """Check one-time ref resolution and pinned manifest evaluation."""

    def test_pins_manifest_to_resolved_commit(self) -> None:
        """Evaluate the manifest from the commit returned by Git."""
        runner = FakeBuildRunner()
        runner.run = lambda arguments: (
            "b" * 40 + "\trefs/heads/main\n"
            if arguments[0] == "git"
            else '{"schemaVersion":1,"revision":"'
            + "b" * 40
            + '","nodes":[],"applications":[]}'
        )
        result = RevisionResolver(runner).resolve(
            RevisionRequest("https://github.example/fleet.git", "refs/heads/main")
        )
        assert result.revision == "b" * 40
        assert result.manifest["schemaVersion"] == 1

    def test_rejects_unapproved_ref_or_manifest(self) -> None:
        """Reject arbitrary refs and manifests without a node list."""
        runner = FakeBuildRunner()
        with pytest.raises(RevisionError):
            RevisionResolver(runner).resolve(
                RevisionRequest("https://github.example/fleet.git", "main")
            )

    def test_rejects_manifest_from_another_revision(self) -> None:
        """Never accept desired state that differs from the fetched commit."""
        runner = FakeBuildRunner()
        runner.run = lambda arguments: (
            "b" * 40 + "\trefs/heads/main\n"
            if arguments[0] == "git"
            else '{"schemaVersion":1,"revision":"'
            + "c" * 40
            + '","nodes":[],"applications":[]}'
        )
        with pytest.raises(RevisionError, match="does not match"):
            RevisionResolver(runner).resolve(
                RevisionRequest("https://github.example/fleet.git", "refs/heads/main")
            )


class TestStageBuilder:
    """Check bounded build staging and closure retention."""

    def test_stages_without_activation_and_retains_root(self) -> None:
        """Build a pinned path and retain it for a later activation."""
        runner = FakeBuildRunner()
        result = StageBuilder(runner).stage(
            StageRequest(
                "https://github.example/fleet.git?rev=" + "a" * 40,
                "/run/hanix/gc-root",
                300,
            )
        )
        assert result.status == "staged"
        assert result.system_path.startswith("/nix/store/")
        assert runner.calls[0][0:2] == ("nix", "build")
        assert runner.calls[1][0:3] == ("nix-store", "--add-root", "/run/hanix/gc-root")

    def test_rejects_unpinned_or_unbounded_build(self) -> None:
        """Reject builds that cannot be safely retained or bounded."""
        runner = FakeBuildRunner()
        with pytest.raises(PrebuildError):
            StageBuilder(runner).stage(
                StageRequest("https://example/fleet", "/run/hanix/root", 300)
            )


class TestActivationManager:
    """Check exact activation and retained rollback behavior."""

    def test_activates_exact_system_and_can_roll_back(self) -> None:
        """Switch to a staged system and retain the previous generation."""
        runner = FakeBuildRunner()
        manager = ActivationManager(runner)
        result = manager.activate(
            ActivationRequest("/nix/store/new-system", "/nix/store/old-system", True)
        )
        manager.rollback(result.rollback_system)
        assert result.active_system == "/nix/store/new-system"
        assert runner.calls[-1] == (
            "/nix/store/old-system/bin/switch-to-configuration",
            "switch",
        )

    def test_rejects_unauthorized_activation(self) -> None:
        """Refuse activation before invoking the system switch command."""
        with pytest.raises(PrebuildError):
            ActivationManager(FakeBuildRunner()).activate(
                ActivationRequest("/nix/store/new", "/nix/store/old", False)
            )
