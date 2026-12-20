# HaNix

HaNix is a NixOS-native platform for declaring a fleet, enrolling nodes,
deploying immutable revisions, and safely running active-passive applications.
Nix owns durable configuration, Python owns orchestration boundaries, systemd
owns process lifecycle, etcd owns distributed runtime state, and ZFS owns
persistent storage.

## Repositories

| Repository | Responsibility |
| --- | --- |
| `hanix` | Core modules, CLI, agent/controller boundaries, deployment, HA and storage contracts |
| `hanix-fleet` | The sole reusable fleet template; private fleets are instantiated from a pinned revision |
| `hanix-registry` | Thin catalog of independently versioned application flakes |
| `hanix-portal` | The first registry-managed HaNix application |

The core never contains application-specific scheduling logic. Applications
declare their contract; HaNix owns eligibility, assignment, readiness and safe
movement.

## Quick start

Use Nix with flakes enabled. KVM/QEMU is recommended for disposable NixOS VM
checks.

```sh
cd hanix
nix develop
pytest -q
ruff check src tests
mypy src
nix flake check --accept-flake-config
```

Focused checks include:

```sh
nix build .#checks.x86_64-linux.installerDirect --accept-flake-config --no-link
nix build .#checks.x86_64-linux.deploy --accept-flake-config --no-link
nix build .#checks.x86_64-linux.haVm --accept-flake-config --no-link
nix build .#checks.x86_64-linux.storageVm --accept-flake-config --no-link
nix build .#checks.x86_64-linux.fleetVm --accept-flake-config --no-link
```

All VM state is disposable. Never substitute a physical disk or production
host for a test target.

## Create and set up a private fleet

Instantiate the canonical fleet template at a reviewed immutable revision:

```sh
nix flake init --template github:SWFL-Electronics/hanix-fleet/<full-commit>#default
```

Set up `groups/common`, one of `groups/masters` or `groups/slaves`, and any
custom groups from each `nodes/<hostname>/configuration.nix`. Put only
hostname, hardware and exceptional network facts in node files. Keep private
credentials encrypted with SOPS and outside the Nix store.

Managed nodes consume an immutable remote flake revision and do not keep a
fleet checkout. Before enrollment, collect hardware facts read-only, prebuild
the exact target configuration, and verify recovery access.

## Deploy an immutable revision

Plan and inspect a full commit before approval; activation preserves the prior
generation for rollback.

```sh
hanix deploy plan \
  --remote github:example/private-fleet \
  --revision <40-hex-commit> --node node-a

hanix deploy apply \
  --remote github:example/private-fleet \
  --revision <40-hex-commit> --node node-a \
  --approve --operation-id deploy-node-a-001 \
  --previous-generation /nix/store/<previous-system-generation>
```

Do not use a branch, mutable path or guessed generation. Runtime failover is
independent of Git; an unbuildable source leaves the current generation in
place.

## The HaNix application standard

Every registry application is a versioned flake exporting metadata and a
native NixOS module. Its contract declares stable identity and source version,
lifecycle, placement eligibility, systemd units, readiness, ports and
endpoints, SSO capabilities, resource limits, storage and dependencies.

See [`wiki/app-standard.md`](wiki/app-standard.md) for the field-by-field
standard and [`hanix-registry/wiki/app-authoring.md`](../hanix-registry/wiki/app-authoring.md)
for the registry workflow.

## Safety boundaries

An expired heartbeat does not prove that an old writer stopped. Stateful
failover remains blocked until a generation-bound release proof or independent
fencing proof exists. Required storage is verified before startup; an empty
local directory is never an acceptable fallback.

Never put private keys, passwords, provider tokens or runtime state in Git, the
Nix store or logs. Human administration and agent identities remain separate.

## Documentation

- [Wiki index](wiki/README.md)
- [Application standard](wiki/app-standard.md)
- [Setup guide](wiki/setup.md)
- [Operations and recovery](wiki/operations.md)
- [Core interfaces](INTERFACES.md)
- [Development checks](DEVELOPMENT.md)
- [Recovery design](RECOVERY.md)
- [Operating runbook](RUNBOOK.md)
- [Migration plan](MIGRATION.md)
