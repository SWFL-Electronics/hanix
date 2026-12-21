{ pkgs, hanixPackage }:

let
  revision = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
  port = 8090;
  unit = "hanix-fixture.service";
  app = {
    schemaVersion = 1;
    instanceId = "hanix-fixture";
    appId = "hanix.fixture";
    version = "1.0.0";
    package = toString (pkgs.writeShellScriptBin "hanix-fixture" "exit 0");
    appType = "singleton";
    units = [ unit ];
    mainUnit = unit;
    inherit port;
    readiness = "http";
    readinessPath = "/ready";
    startupTimeout = 15;
    shutdownTimeout = 5;
    resources = { cpuShares = 10; memoryBytes = 33554432; };
    dependencies = [ ];
    storage = [ ];
    storageRequired = false;
    capabilities = { sso = false; storage = false; vip = false; web = false; };
    web = { enable = false; domain = null; serveVip = false; };
    sso = { enable = false; provider = null; };
  };
  appSpec = app // {
    specDigest = builtins.hashString "sha256" (builtins.toJSON app);
  };
  fixture = pkgs.writeText "hanix-fixture-server.py" ''
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/ready":
                self.send_error(404)
                return
            body = b"ready"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    HTTPServer(("0.0.0.0", ${toString port}), Handler).serve_forever()
  '';
  desired = {
    schemaVersion = 1;
    inherit revision;
    applications = [ (appSpec // { eligibleNodes = [ "worker-a" "worker-b" ]; }) ];
    nodes = [
      { hostname = "controller"; role = "master"; groups = [ "common" "masters" ]; applications = [ ]; }
      { hostname = "worker-a"; role = "slave"; groups = [ "common" "slaves" ]; applications = [ "hanix-fixture" ]; }
      { hostname = "worker-b"; role = "slave"; groups = [ "common" "slaves" ]; applications = [ "hanix-fixture" ]; }
    ];
  };
  worker = name: address: { ... }: {
    imports = [ ../nix/modules/agent.nix (import ../nix/modules/application.nix { name = "hanix-fixture"; }) ];
    networking.hostName = name;
    environment.systemPackages = [ pkgs.etcd pkgs.curl pkgs.iptables ];
    environment.etc."hanix/fleet-revision".text = revision;
    environment.etc."hanix/apps/hanix-fixture.json".text = builtins.toJSON appSpec;
    services.hanix.hanixapp.hanix-fixture = {
      enabled = true;
      units = [ unit ];
      mainUnit = unit;
      inherit port;
      readiness = "http";
      readinessPath = "/ready";
      startupTimeout = 15;
    };
    services.hanix.agent = {
      enable = true;
      command = [
        "${hanixPackage}/bin/hanix-agent"
        "--node-id" name
        "--hostname" name
        "--role" "slave"
        "--address" address
        "--endpoint" "controller"
        "--interval" "1"
      ];
    };
    systemd.services.hanix-agent = {
      after = [ "network-online.target" ];
      environment.PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION = "python";
    };
    systemd.services.hanix-fixture = {
      description = "Scheduler-controlled HaNix integration fixture";
      serviceConfig = {
        ExecStart = "${pkgs.python3}/bin/python ${fixture}";
        Restart = "no";
      };
    };
  };
in
{
  name = "hanix-scheduler-controlled-systemd-ha";
  nodes = {
    controller = { ... }: {
      imports = [ ../nix/modules/etcd.nix ];
      networking.hostName = "controller";
      networking.firewall.allowedTCPPorts = [ 2379 ];
      environment.systemPackages = [ pkgs.etcd ];
      environment.etc."hanix/fleet-revision".text = revision;
      environment.etc."hanix/desired-manifest.json".text = builtins.toJSON desired;
      services.hanix.etcd = {
        enable = true;
        name = "controller";
        initialCluster = "controller=http://127.0.0.1:2380";
        initialState = "new";
        clientUrl = "http://127.0.0.1:2379";
        peerUrl = "http://127.0.0.1:2380";
      };
      systemd.services.hanix-controller = {
        description = "HaNix integration test controller";
        after = [ "hanix-etcd.service" ];
        requires = [ "hanix-etcd.service" ];
        serviceConfig = {
          ExecStart = "${hanixPackage}/bin/hanix-controller --controller-id controller --session-id integration-controller --interval 1";
          Environment = "PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python";
          Restart = "on-failure";
          RestartSec = 1;
        };
      };
    };
    worker-a = worker "worker-a" "192.0.2.11";
    worker-b = worker "worker-b" "192.0.2.12";
  };
  testScript = ''
    import time

    start_all()
    controller.wait_for_unit("hanix-etcd.service", timeout=60)
    worker_a.wait_for_unit("hanix-agent.service", timeout=60)
    worker_b.wait_for_unit("hanix-agent.service", timeout=60)
    for machine in [worker_a, worker_b]:
        machine.succeed("test $(systemctl show hanix-fixture.service -p LoadState --value) = loaded")
        machine.succeed("test -z $(systemctl show hanix-fixture.service -p WantedBy --value)")
        machine.succeed("! systemctl is-active --quiet hanix-fixture.service")
    controller.succeed("! systemctl is-active --quiet hanix-controller.service")

    controller.succeed("systemctl start hanix-controller.service")
    controller.wait_for_unit("hanix-controller.service", timeout=60)

    def active_workers():
        return [machine for machine in [worker_a, worker_b]
                if machine.succeed("systemctl is-active hanix-fixture.service || true").strip() == "active"]

    def wait_for_owner(previous=None, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            active = active_workers()
            if len(active) > 1:
                raise AssertionError("fixture service ran on both workers")
            if len(active) == 1 and active[0] is not previous:
                active[0].wait_until_succeeds("curl -fsS http://127.0.0.1:${toString port}/ready", timeout=10)
                return active[0]
            time.sleep(1)
        raise AssertionError("scheduler did not produce one ready owner")

    owner = wait_for_owner()
    controller.wait_until_succeeds(
        "${pkgs.etcd}/bin/etcdctl --endpoints=http://127.0.0.1:2379 get /hanix/v1/apps/hanix-fixture/status | grep -q healthy",
        timeout=20,
    )
    owner.succeed("systemctl kill --signal=SIGKILL hanix-fixture.service")
    replacement = wait_for_owner(previous=owner)
    assert replacement is not owner
    assert len(active_workers()) == 1

    replacement.succeed("systemctl restart hanix-agent.service")
    replacement.wait_for_unit("hanix-agent.service", timeout=30)
    owner = wait_for_owner(timeout=60)
    assert len(active_workers()) == 1

    other = worker_b if owner is worker_a else worker_a
    owner.succeed("iptables -I OUTPUT 1 -d controller -p tcp --dport 2379 -j DROP")
    owner.wait_until_succeeds("! systemctl is-active --quiet hanix-fixture.service", timeout=20)
    time.sleep(12)
    assert not active_workers(), "partitioned owner must not overlap with a replacement"
    assert other.succeed("systemctl is-active hanix-fixture.service || true").strip() != "active"
    owner.succeed("iptables -D OUTPUT -d controller -p tcp --dport 2379 -j DROP")
    recovered = wait_for_owner(timeout=60)
    assert len(active_workers()) == 1
    recovered.succeed("curl -fsS http://127.0.0.1:${toString port}/ready")
  '';
}
