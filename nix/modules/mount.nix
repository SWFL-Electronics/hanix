{ config, lib, pkgs, ... }:

let
  mounts = config.services.hanix.sharedMounts;
  filesystemEntries = lib.filterAttrs
    (_: settings: builtins.isString settings.device && builtins.isString settings.fsType)
    config.fileSystems;
  storageMounts = lib.mapAttrsToList (mountPath: settings: {
    inherit mountPath;
    source = settings.device;
    filesystem = settings.fsType;
  }) filesystemEntries;
  mountConfig = name: settings: {
    fileSystems.${settings.mountPath} = {
      device = settings.source;
      fsType = "nfs4";
      options = [ "_netdev" "hard" "timeo=600" "retrans=2" ];
    };
    systemd.services."hanix-mount-${name}" = {
      description = "HaNix shared mount identity ${name}";
      after = [ "${lib.escapeSystemdUnit settings.mountPath}.mount" ];
      requires = [ "${lib.escapeSystemdUnit settings.mountPath}.mount" ];
      wantedBy = [ "multi-user.target" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${pkgs.bash}/bin/bash -c 'test \"$(cat ${settings.markerFile})\" = \"${settings.markerValue}\"'";
      };
    };
  };
in
{
  options.services.hanix.sharedMounts = lib.mkOption {
    type = lib.types.attrsOf (lib.types.submodule ({ ... }: {
      options = {
        mountPath = lib.mkOption { type = lib.types.str; };
        source = lib.mkOption { type = lib.types.str; description = "NFSv4 source."; };
        markerFile = lib.mkOption { type = lib.types.str; };
        markerValue = lib.mkOption { type = lib.types.str; };
      };
    }));
    default = { };
  };

  config.fileSystems = lib.mapAttrs'
    (name: settings: lib.nameValuePair settings.mountPath
      (mountConfig name settings).fileSystems.${settings.mountPath})
    mounts;
  config.systemd.services = lib.mapAttrs'
    (name: settings: lib.nameValuePair "hanix-mount-${name}"
      (mountConfig name settings).systemd.services."hanix-mount-${name}")
    mounts;
  config.environment.etc."hanix/storage-mounts.json".text = builtins.toJSON storageMounts;
}
