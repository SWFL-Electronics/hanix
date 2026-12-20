# External Git recovery

HaNix deployment accepts only an externally reachable, immutable revision. A
Forgejo checkout is an authoring convenience; it is never the only source from
which a node can rebuild.

## Canonical sources

The release operator publishes immutable GitHub commits and keeps these refs
recoverable outside the editing host:

| Component | Canonical deploy source | Required input |
|---|---|---|
| `hanix` | GitHub repository for the core platform | full commit and locked flake inputs |
| `hanix-fleet` | GitHub repository for the fleet template/private fleet snapshot | full commit and locked flake inputs |
| `hanix-registry` | GitHub repository for the application catalog | full commit and locked flake inputs |

The private fleet's repository URL, deploy ref, and read credential are
operator-supplied runtime values; they are not embedded in this repository.
Every transitive flake input is retained by its lock file and must be
fetchable from GitHub or another independently verified mirror before a
revision is eligible for deployment.

## Recovery procedure

1. Obtain the intended full commit IDs and lock files from the canonical
   GitHub sources.
2. Provision a short-lived read credential under `/run` on the controller;
   never put it in the Nix store, Git, or command output.
3. Resolve the approved ref once, evaluate the manifest at that exact commit,
   and reject missing transitive inputs.
4. Build the node closure remotely with `--no-write-lock-file` and retain its
   GC root before activation.
5. Activate only after operator approval; retain the previous generation for
   rollback and reconcile the observed generation after interruptions.

Forgejo outage recovery uses the canonical GitHub commit and its complete lock
graph. No Forgejo API, local checkout, automatic mirror update, or credential
repair is required during rebuild. If a canonical source or transitive input
is unavailable, deployment stops before activation.

## Audit and outage simulation

The reusable fleet template lives only in the pinned `hanix-fleet` repository.
The private fleet locks its core, registry, SOPS and nixpkgs inputs and does not
depend on a core-embedded template or a node-side Git checkout. Before a
rebuild, verify the private fleet's immutable commit and every locked input are
available from the authorized external source.

No automatic remote changes are performed by this workflow.
## Storage backup policy

Persistent application datasets use ZFS snapshots and explicit send/receive
transfers to an off-host destination. The initial policy requires an operator-
defined RPO and restore-marker verification; it never automatically promotes an
asynchronous replica. Database-consistent backups remain the responsibility of
the database provider. A single NFS server remains one failure domain, not
storage HA.
