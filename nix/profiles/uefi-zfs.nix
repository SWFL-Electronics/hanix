{ lib, ... }:

{
  options.hanix.hardwareProfile = lib.mkOption {
    type = lib.types.enum [ "uefi-zfs" ];
    default = "uefi-zfs";
    description = "Explicit hardware profile selected by the node configuration.";
  };

  config = {
    boot.loader.grub.enable = false;
    boot.loader.systemd-boot.enable = true;
    boot.loader.efi.canTouchEfiVariables = lib.mkDefault true;
    boot.supportedFilesystems = [ "zfs" ];
  };
}
