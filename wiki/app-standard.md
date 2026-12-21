# HaNix application standard

An application is an independent versioned Nix flake with a package, a native
NixOS module and a typed catalog record. The registry pins each app and
aggregates the records and modules. The private fleet pins core and registry
independently. Groups choose enabled applications; nodes choose their groups.

## Group declaration

The public enable option is:

```nix
services.hanix.hanixapp.example.enabled = true;
```

All registered applications use this option. Core declares typed common
settings for instance lifecycle, eligibility, managed units, main unit, port,
web and VIP behavior, SSO capabilities, resources, dependencies, storage,
readiness and startup/shutdown timeouts. HTTP readiness apps declare their
absolute `readinessPath` in the same common contract; the agent probes that
path on the main unit only. Each app module declares its own
typed settings below the same `hanixapp.<name>` path and uses `mkIf enabled`
to configure its package, user, service and required state.

The registry adds no application names, domains or credentials by hand. The
app flake owns its defaults and exported contract; the registry lock file pins
the app source. Unknown app names and invalid or unsupported contract values
fail Nix evaluation.

## Runtime contract

Nix installs application packages and allowlisted systemd units without
starting managed workload units at boot. Core infrastructure retains ordinary
boot activation. The agent reports installed unit state and the controller
owns start/stop, assignment generations, readiness and failover. Caddy
publishes only verified current endpoints. App modules must not implement a
second scheduler or expose private services directly.

## Application metadata

Every catalog entry supplies schema version, stable app and instance IDs,
version, supported systems, module and package, unit allowlist and primary
unit, readiness policy and timeouts, ports and web/SSO/VIP capabilities,
dependencies, resource needs and storage requirements. IDs are unique and
stable; secrets never appear in metadata or generated manifests.

## Verification

App repositories run their package and NixOS module checks. The registry
evaluates a registered app through the canonical option and rejects invalid
catalog metadata. The consuming private fleet pins the registry lock revision
and is rebuilt from an immutable remote Git revision before deployment is
reported complete.
