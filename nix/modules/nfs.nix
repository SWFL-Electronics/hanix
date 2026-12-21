{ config, lib, pkgs, ... }:

let
  settings = config.services.hanix.nfsProvider;
  exportLine = "${settings.exportPath} ${lib.concatMapStringsSep " " (client: "${client}(rw,sync,root_squash,no_subtree_check,fsid=0)") settings.authorizedClients}";
in
{
  options.services.hanix.nfsProvider = {
    enable = lib.mkEnableOption "the HaNix NFS storage provider";
    exportPath = lib.mkOption {
      type = lib.types.str;
      description = "Existing ZFS-backed directory exported by the provider.";
    };
    authorizedClients = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Explicit client networks or addresses allowed to mount.";
    };
    providerNode = lib.mkOption {
      type = lib.types.str;
      description = "Declarative node identity hosting this native provider.";
    };
  };

  config = lib.mkIf settings.enable {
    assertions = [
      {
        assertion = lib.hasPrefix "/" settings.exportPath;
        message = "NFS exportPath must be absolute";
      }
      {
        assertion = settings.authorizedClients != [ ];
        message = "NFS provider requires explicit authorized clients";
      }
      {
        assertion = settings.providerNode != "";
        message = "NFS provider requires a fixed provider node";
      }
    ];
    services.nfs.server.enable = true;
    services.nfs.server.exports = exportLine;
    systemd.services.hanix-nfs-provider = {
      description = "HaNix native NFS provider readiness";
      wantedBy = [ "multi-user.target" ];
      after = [ "nfs-server.service" "local-fs.target" ];
      requires = [ "nfs-server.service" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStartPre = "${pkgs.util-linux}/bin/findmnt --noheadings --types zfs --target ${settings.exportPath}";
        ExecStart = "${pkgs.coreutils}/bin/test -d ${settings.exportPath}";
      };
    };
  };
}
