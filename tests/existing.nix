{ pkgs, nixpkgs, ... }:

let
  alternateSystem = nixpkgs.lib.nixosSystem {
    system = pkgs.system;
    modules = [
      (nixpkgs + "/nixos/modules/virtualisation/qemu-vm.nix")
      ({ ... }: {
        system.stateVersion = "24.11";
        environment.etc."hanix-generation".text = "alternate";
      })
    ];
  };
in

{
  name = "hanix-existing-host-preservation";
  nodes.machine = { ... }: {
    virtualisation.emptyDiskImages = [ 2048 ];
    imports = [ ../nix/profiles/uefi-zfs.nix ];
    environment.systemPackages = with pkgs; [ gptfdisk zfs ];
    system.extraDependencies = [ alternateSystem.config.system.build.toplevel ];
    networking.hostId = "deadbeef";
  };

  testScript = ''
    machine.wait_for_unit("multi-user.target")
    machine.succeed("sgdisk --zap-all /dev/vdb")
    machine.succeed("sgdisk -n 1:1M:+512M -t 1:EF00 -n 2:0:0 -t 2:BF00 /dev/vdb")
    machine.succeed("zpool create existing /dev/vdb2")
    machine.succeed("mkdir -p /mnt/existing && zfs create -o mountpoint=/mnt/existing existing/root")
    machine.succeed("printf preserved > /mnt/existing/marker")
    machine.succeed("test -f /mnt/existing/marker")
    machine.succeed("zpool status existing")
    machine.succeed("systemctl is-system-running --wait")
    machine.succeed("nix-env -p /nix/var/nix/profiles/system --set /run/current-system")
    machine.succeed("nix-env -p /nix/var/nix/profiles/system --set ${alternateSystem.config.system.build.toplevel}")
    machine.succeed("nix-env -p /nix/var/nix/profiles/system --rollback")
    machine.succeed("test \"$(readlink -f /nix/var/nix/profiles/system)\" = \"$(readlink -f /run/current-system)\"")
    machine.succeed("test -f /mnt/existing/marker")
  '';
}
