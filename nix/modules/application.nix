{ name }:
{ config, lib, ... }:

let
  inherit (lib) mkEnableOption mkOption types;
  settings = config.services.hanix.hanixapp.${name};
in
{
  options.services.hanix.hanixapp.${name} = {
    enabled = mkEnableOption "the ${name} HaNix application";
    appType = mkOption { type = types.enum [ "singleton" "global" "native" ]; default = "singleton"; };
    placement = {
      groups = mkOption { type = types.listOf types.str; default = [ ]; };
      nodes = mkOption { type = types.listOf types.str; default = [ ]; };
    };
    capabilities = {
      sso = mkOption { type = types.bool; default = false; };
      storage = mkOption { type = types.bool; default = false; };
    };
    units = mkOption { type = types.listOf types.str; default = [ ]; };
    mainUnit = mkOption { type = types.nullOr types.str; default = null; };
    port = mkOption { type = types.nullOr types.port; default = null; };
    web = {
      enable = mkOption { type = types.bool; default = false; };
      domain = mkOption { type = types.nullOr types.str; default = null; };
      serveVip = mkOption { type = types.bool; default = false; };
    };
    sso = {
      enable = mkOption { type = types.bool; default = false; };
      provider = mkOption { type = types.nullOr types.str; default = null; };
      authUrl = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = "Private HTTP forward-auth endpoint used by generated Caddy routes.";
      };
    };
    resources = {
      cpuShares = mkOption { type = types.ints.positive; default = 100; };
      memoryBytes = mkOption { type = types.nullOr types.ints.positive; default = null; };
      diskBytes = mkOption { type = types.nullOr types.ints.positive; default = null; };
    };
    storage = mkOption { type = types.listOf types.str; default = [ ]; };
    storageRequired = mkOption { type = types.bool; default = false; };
    dependencies = mkOption { type = types.listOf types.str; default = [ ]; };
    readiness = mkOption { type = types.enum [ "systemd" "tcp" "http" ]; default = "systemd"; };
    readinessPath = mkOption {
      type = types.str;
      default = "/health";
      description = "Absolute HTTP path used by the scheduler readiness probe.";
    };
    readinessHost = mkOption {
      type = types.str;
      default = "127.0.0.1";
      description = "Host used by TCP and HTTP readiness probes.";
    };
    startupTimeout = mkOption { type = types.ints.positive; default = 30; };
    shutdownTimeout = mkOption { type = types.ints.positive; default = 30; };
  };

  config.assertions = [
    { assertion = !settings.web.enable || settings.port != null; message = "app ${name} web mode requires a valid port"; }
    { assertion = !settings.sso.enable || settings.sso.provider != null; message = "app ${name} SSO requires an explicit provider"; }
    { assertion = !settings.sso.enable || settings.sso.authUrl != null; message = "app ${name} SSO requires an explicit forward-auth URL"; }
    { assertion = !settings.sso.enable || settings.capabilities.sso; message = "app ${name} does not support SSO"; }
    { assertion = !settings.storageRequired || (settings.capabilities.storage && settings.storage != [ ]); message = "app ${name} requires supported storage"; }
    { assertion = !(settings.placement.groups != [ ] && settings.placement.nodes != [ ]); message = "app ${name} placement cannot mix groups and nodes"; }
    { assertion = !settings.web.serveVip || settings.web.enable; message = "app ${name} VIP publication requires web.enable"; }
    { assertion = settings.readiness != "http" || (builtins.substring 0 1 settings.readinessPath == "/"); message = "app ${name} HTTP readiness path must be absolute"; }
    { assertion = !settings.enabled || settings.appType != "singleton" || settings.mainUnit != null; message = "app ${name} singleton requires a main unit"; }
  ];
}
