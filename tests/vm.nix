{ pkgs, ... }:

{
  name = "hanix-foundation";
  nodes.machine = { ... }: {
    virtualisation.emptyDiskImages = [ 2048 ];
    imports = [
      ../nix/profiles/uefi-zfs.nix
      ../nix/profiles/admin.nix
    ];
    hanix.hardwareProfile = "uefi-zfs";
    networking.hostId = "deadbeef";
    environment.systemPackages = with pkgs; [ dosfstools gptfdisk zfs ];
    networking.firewall.allowedTCPPorts = [ ];
    systemd.services.hanix-fixture = {
      description = "Synthetic HaNix fixture service";
      wantedBy = [ "multi-user.target" ];
      serviceConfig.ExecStart = "${pkgs.coreutils}/bin/sleep 600";
    };
  };

  testScript = ''
    machine.wait_for_unit("hanix-fixture.service", timeout=30)
    machine.succeed("systemctl is-active hanix-fixture.service")
    machine.wait_for_unit("sshd.service", timeout=30)
    machine.succeed("ssh-keygen -q -t ed25519 -N \"\" -f /tmp/test-key")
    machine.succeed("install -d -m 700 -o moss -g users /home/moss/.ssh")
    machine.succeed("install -m 600 -o moss -g users /tmp/test-key.pub /home/moss/.ssh/authorized_keys")
    machine.succeed("ssh -o BatchMode=yes -o StrictHostKeyChecking=no -i /tmp/test-key moss@localhost sudo -n true")
    machine.fail("ssh -o BatchMode=yes -o StrictHostKeyChecking=no -i /tmp/test-key root@localhost true")
    machine.succeed("ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub")
    machine.shutdown()
    machine.start()
    machine.wait_for_unit("sshd.service", timeout=30)
    machine.wait_for_open_port(22, timeout=30)
    machine.succeed("ssh -o BatchMode=yes -o StrictHostKeyChecking=no -i /tmp/test-key moss@localhost sudo -n true")
    machine.succeed("sgdisk --zap-all /dev/vdb")
    machine.succeed("sgdisk -n 1:1M:+512M -t 1:EF00 -n 2:0:0 -t 2:BF00 /dev/vdb")
    machine.succeed("mkfs.vfat /dev/vdb1")
    machine.succeed("zpool create -o ashift=12 -O compression=lz4 -O atime=off -O dedup=off -O recordsize=128K -O mountpoint=none hanix-test /dev/vdb2")
    machine.succeed("zfs create -o mountpoint=/mnt/hanix-test hanix-test/root")
    machine.succeed("zfs create -o mountpoint=/mnt/hanix-test/data -o recordsize=1M hanix-test/data")
    machine.succeed("zpool status hanix-test")
    machine.succeed("zfs get -H -o value compression hanix-test/root | grep -qx lz4")
    machine.succeed("zfs get -H -o value dedup hanix-test/root | grep -qx off")
    machine.succeed("test -d /mnt/hanix-test/data")
    machine.fail("zpool create hanix-test-repeat /dev/vdb2")
  '';
}
