# Setup guide

This guide covers authoring and disposable validation. It does not authorize
installation on physical hosts.

## Prerequisites

- NixOS or compatible Nix with flakes enabled;
- Git and access to immutable source revisions;
- KVM/QEMU for disposable NixOS VM checks;
- a private fleet repository and out-of-band recovery secrets.

Do not place private keys or passwords in the fleet repository.

## Build the core

```sh
cd hanix
nix develop
pytest -q
ruff check src tests
mypy src
nix flake check --accept-flake-config
```

## Create the private fleet

```sh
nix flake init --template github:SWFL-Electronics/hanix-fleet/<full-commit>#default
cd /srv/authoring/private-hanix-fleet
```

Use each node's `configuration.nix` imports to select common, one role group,
and optional custom groups. Keep hardware and host-specific network facts in
the node file. Group files hold shared services and application enablement.

## Pin the registry

The private fleet consumes a locked registry revision. The workspace fixture
uses a local path only because these repositories are local development
fixtures; a production fleet must use an immutable remote URL and recoverable
transitive lock inputs.

```sh
nix flake lock --update-input registry
nix flake check --impure --accept-flake-config
```

Review metadata, module checks and the lock diff before enabling an app.

## Enrollment and deployment

1. Discover hardware read-only.
2. Generate and review a node plan.
3. Prebuild the exact target configuration.
4. Verify SSH and recovery access.
5. Enroll one disposable or explicitly approved node.
6. Use `deploy plan`, inspect the closure, then use approval-gated `deploy apply`.
7. Confirm generation, heartbeat, unit status and readiness.
8. Test rollback before migrating another node.

Keep the three-member control-plane quorum healthy during migration. A desktop
slave is not required for control-plane quorum.
