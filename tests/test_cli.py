"""Tests for the HaNix command-line foundation."""

import json

import pytest

from hanix.cli import CommandLine


class TestCommandLine:
    """Checks the initial stable CLI surface."""

    def test_help_lists_stable_commands(self) -> None:
        """Ensures every documented command family is exposed."""
        output = CommandLine().help()
        assert "fleet init" in output
        assert "deploy apply" in output
        assert "status" in output

    def test_deploy_plan_is_read_only(self, capsys) -> None:
        """Print a pinned plan without activating a system."""
        result = CommandLine().run(
            [
                "deploy",
                "plan",
                "--remote",
                "https://example/fleet.git",
                "--revision",
                "a" * 40,
                "--node",
                "node-a",
            ]
        )
        assert result == 0
        assert '"activation": "not performed"' in capsys.readouterr().out

    def test_deploy_apply_activates_and_status_reads_persisted_result(
        self, monkeypatch, tmp_path, capsys
    ) -> None:
        """Run the synchronous deployment path and retain its final state."""

        class Runner:
            """Simulate immutable build and remote generation verification."""

            def __init__(self) -> None:
                self.active = "/nix/store/" + "b" * 32 + "-old-system"

            def run(self, arguments: tuple[str, ...]) -> str:
                if arguments[0] == "nix" and arguments[1] == "build":
                    return "/nix/store/" + "a" * 32 + "-new-system\n"
                if arguments[0] == "ssh" and "switch-to-configuration" in arguments[-1]:
                    digest = "b" if "b" * 32 in arguments[-1] else "a"
                    name = "old-system" if digest == "b" else "new-system"
                    self.active = "/nix/store/" + digest * 32 + "-" + name
                if arguments[0] == "ssh" and arguments[-1].startswith("readlink"):
                    return self.active
                return "pinned metadata"

        class Etcd:
            """Provide an installed manifest with no app units to drain."""

            def __init__(self, endpoints) -> None:
                self.endpoints = endpoints

            def connect(self) -> None:
                return

            def close(self) -> None:
                return

            def get(self, key: str):
                if key.endswith("/installed/node-a"):
                    return b'{"applications": []}'
                return None

            def get_prefix(self, prefix: str):
                return ()

            def put(self, key: str, value: str, lease=None) -> None:
                return

            def grant_lease(self, ttl: int):
                return object()

            def revoke_lease(self, lease) -> None:
                return

        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        runner = Runner()
        monkeypatch.setattr("hanix.cli.ProcessRunner", lambda: runner)
        monkeypatch.setattr("hanix.cli.EtcdClient", Etcd)
        arguments = [
            "deploy",
            "apply",
            "--remote",
            "https://example/fleet.git",
            "--revision",
            "a" * 40,
            "--node",
            "node-a",
            "--target",
            "192.0.2.11",
            "--etcd-endpoint",
            "192.0.2.10",
            "--operation-id",
            "op-1",
            "--previous-generation",
            "/nix/store/" + "b" * 32 + "-old-system",
            "--approve",
        ]
        assert CommandLine().run(arguments) == 0
        assert json.loads(capsys.readouterr().out)["state"] == "succeeded"
        assert CommandLine().run(["deploy", "rollback", "op-1", "--approve"]) == 0
        assert json.loads(capsys.readouterr().out)["state"] == "rolled_back"
        assert CommandLine().run(["deploy", "status", "op-1"]) == 0
        assert json.loads(capsys.readouterr().out)["state"] == "rolled_back"

    def test_deploy_apply_requires_approval(self) -> None:
        """Require explicit approval before queueing deployment work."""
        with pytest.raises(SystemExit):
            CommandLine().run(
                [
                    "deploy",
                    "apply",
                    "--remote",
                    "https://example/fleet.git",
                    "--revision",
                    "a" * 40,
                    "--node",
                    "node-a",
                    "--operation-id",
                    "op-1",
                    "--previous-generation",
                    "/nix/store/old",
                ]
            )
