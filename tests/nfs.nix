{ pkgs, ... }:

{
  name = "hanix-nfs-provider";
  nodes = {
    server = { ... }: {
      imports = [ ../nix/modules/nfs.nix ];
      networking.firewall.allowedTCPPorts = [ 2049 ];
      boot.supportedFilesystems = [ "zfs" ];
      networking.hostId = "deadbeef";
      environment.systemPackages = [ pkgs.zfs ];
      virtualisation.emptyDiskImages = [ 1024 ];
      services.hanix.nfsProvider = {
        enable = true;
        exportPath = "/srv/hanix/data";
        authorizedClients = [ "client" ];
        providerNode = "server";
      };
    };
    client = { ... }: {
      boot.supportedFilesystems = [ "nfs" ];
      environment.systemPackages = [ pkgs.nfs-utils ];
      fileSystems."/mnt/hanix" = {
        device = "server:/";
        fsType = "nfs";
        options = [ "vers=4" "proto=tcp" ];
      };
      systemd.mounts = [ {
        what = "server:/";
        where = "/mnt/hanix";
        type = "nfs";
        options = "vers=4,proto=tcp";
        wantedBy = [ "multi-user.target" ];
        after = [ "network-online.target" ];
        wants = [ "network-online.target" ];
      } ];
    };
    outsider = { ... }: {
      environment.systemPackages = [ pkgs.nfs-utils ];
    };
  };
  testScript = ''
    start_all()
    server.succeed("zpool create -o ashift=12 -O compression=lz4 -O dedup=off -O mountpoint=none hanix-data /dev/vdb")
    server.succeed("zfs create -o mountpoint=/srv/hanix/data hanix-data/apps && chmod 0777 /srv/hanix/data")
    server.succeed("systemctl restart hanix-nfs-provider.service")
    server.wait_for_unit("hanix-nfs-provider.service", timeout=60)
    try:
        client.wait_for_unit("mnt-hanix.mount", timeout=60)
    except Exception:
        print(client.succeed("systemctl status mnt-hanix.mount --no-pager || true; journalctl -u mnt-hanix.mount --no-pager || true"))
        raise
    client.succeed("echo preserved > /mnt/hanix/data.txt")
    client.succeed("grep -qx preserved /mnt/hanix/data.txt")
    outsider.succeed("mkdir -p /mnt/unauthorized")
    outsider.fail("mount -t nfs -o vers=4 server:/srv/hanix/data /mnt/unauthorized")
  '';
}
