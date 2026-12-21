"""Tests for immutable remote prebuild planning."""

import pytest

from hanix.deployment import (
    PrebuildError,
    PrebuildRequest,
    RemoteActivationManager,
    RemoteActivationRequest,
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
        assert "#" not in result.flake_reference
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
        assert runner.calls[2][0:3] == ("nix-store", "--add-root", "/run/hanix/gc-root")

    def test_rejects_unpinned_or_unbounded_build(self) -> None:
        """Reject builds that cannot be safely retained or bounded."""
        runner = FakeBuildRunner()
        with pytest.raises(PrebuildError):
            StageBuilder(runner).stage(
                StageRequest("https://example/fleet", "/run/hanix/root", 300)
            )


class RemoteRunner:
    """Simulate a remote system with a controlled current generation."""

    def __init__(self) -> None:
        """Initialize command capture and active generation."""
        self.calls: list[tuple[str, ...]] = []
        self.active = "/nix/store/" + "b" * 32 + "-old-system"

    def run(self, arguments: tuple[str, ...]) -> str:
        """Capture remote operations and apply the synthetic system switch."""
        self.calls.append(arguments)
        if arguments[0] == "ssh" and "switch-to-configuration" in arguments[-1]:
            digest = "b" if "b" * 32 in arguments[-1] else "a"
            name = "old-system" if digest == "b" else "new-system"
            self.active = "/nix/store/" + digest * 32 + "-" + name
        if arguments[0] == "ssh" and arguments[-1].startswith("readlink"):
            return self.active
        return ""


class TestRemoteActivationManager:
    """Check immutable copy, strict SSH, generation guard, and activation."""

    def test_copies_and_verifies_exact_remote_generation(self) -> None:
        """Activate only from the expected previous generation."""
        runner = RemoteRunner()
        target = "/nix/store/" + "a" * 32 + "-new-system"
        previous = "/nix/store/" + "b" * 32 + "-old-system"
        active = RemoteActivationManager(runner).activate(
            RemoteActivationRequest("192.0.2.11", "moss", target, previous, True)
        )
        assert active == target
        assert runner.calls[1][0:4] == ("bash", "-o", "pipefail", "-c")
        assert "nix-store --query --requisites" in runner.calls[1][4]
        assert (
            "sudo -n /run/current-system/sw/bin/nix-store --import"
            in runner.calls[1][4]
        )
        assert "moss@192.0.2.11" in runner.calls[1][4]
        assert runner.calls[0][1:3] == ("-o", "BatchMode=yes")
        assert "--set " + target in runner.calls[2][-1]
        assert "switch-to-configuration switch" in runner.calls[3][-1]
        assert runner.calls[4][-1] == "readlink -f /run/current-system"

    def test_waits_for_current_system_to_follow_activation(self) -> None:
        """Allow activation to publish the new symlink after systemd returns."""
        class DelayedRemoteRunner(RemoteRunner):
            def __init__(self) -> None:
                super().__init__()
                self.pending_reads = 2

            def run(self, arguments: tuple[str, ...]) -> str:
                self.calls.append(arguments)
                if arguments[0] == "ssh" and "switch-to-configuration" in arguments[-1]:
                    self.target = "/nix/store/" + "a" * 32 + "-new-system"
                    return ""
                if arguments[0] == "ssh" and arguments[-1].startswith("readlink"):
                    if self.pending_reads:
                        self.pending_reads -= 1
                        return self.active
                    self.active = self.target
                    return self.active
                return ""

        runner = DelayedRemoteRunner()
        target = "/nix/store/" + "a" * 32 + "-new-system"
        previous = "/nix/store/" + "b" * 32 + "-old-system"
        active = RemoteActivationManager(runner).activate(
            RemoteActivationRequest("192.0.2.11", "moss", target, previous, True)
        )
        assert active == target

    def test_rejects_changed_generation_before_activation(self) -> None:
        """Prevent a stale plan from replacing a different active system."""
        runner = RemoteRunner()
        with pytest.raises(PrebuildError, match="changed"):
            RemoteActivationManager(runner).activate(
                RemoteActivationRequest(
                    "192.0.2.11",
                    "moss",
                    "/nix/store/" + "a" * 32 + "-new-system",
                    "/nix/store/" + "c" * 32 + "-other-system",
                    True,
                )
            )
        assert not any("switch-to-configuration" in call[-1] for call in runner.calls)

    def test_rolls_back_only_the_recorded_active_generation(self) -> None:
        """Restore and verify the retained prior generation."""
        runner = RemoteRunner()
        runner.active = "/nix/store/" + "a" * 32 + "-new-system"
        request = RemoteActivationRequest(
            "192.0.2.11",
            "moss",
            "/nix/store/" + "a" * 32 + "-new-system",
            "/nix/store/" + "b" * 32 + "-old-system",
            True,
        )
        assert (
            RemoteActivationManager(runner).rollback(request) == request.previous_system
        )
        assert runner.calls[-1][0] == "ssh"
        assert "--set " + request.previous_system in runner.calls[-3][-1]
