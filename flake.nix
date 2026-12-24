{
  description = "HaNix fleet platform";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-24.11";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      eachSystem = f: nixpkgs.lib.genAttrs systems (system: f (import nixpkgs { inherit system; }));
      packageFor = pkgs: pkgs.python312Packages.buildPythonApplication {
        pname = "hanix";
        version = "0.1.0";
        pyproject = true;
        src = ./.;
        build-system = [ pkgs.python312Packages.setuptools ];
        propagatedBuildInputs = [ pkgs.python312Packages.etcd3 pkgs.python312Packages.psutil pkgs.python312Packages.dbus-next ];
      };
    in {
      nixosModules.default = {
        imports = [
          ./nix/modules/agent.nix
          ./nix/modules/etcd.nix
          ./nix/modules/mount.nix
          ./nix/modules/nfs.nix
        ];
      };
      applicationOptions = name: import ./nix/modules/application.nix { inherit name; };
      packages = eachSystem (pkgs: {
        default = packageFor pkgs;
      });
      devShells = eachSystem (pkgs: {
        default = pkgs.mkShell {
          packages = with pkgs; [ python312 ruff mypy python312Packages.pytest python312Packages.etcd3 python312Packages.psutil python312Packages.dbus-next ];
        };
      });
      checks = eachSystem (pkgs:
        let
          hanixPackage = packageFor pkgs;
          python = pkgs.python312.withPackages (ps: [ ps.etcd3 ps.psutil ps.dbus-next ]);
        in {
        import = pkgs.runCommand "hanix-import" { nativeBuildInputs = [ python ]; } ''
          PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python PYTHONPATH=${./src} ${python}/bin/python -c 'from hanix.cli import CommandLine; print(CommandLine().help())'
          touch $out
        '';
        tests = pkgs.runCommand "hanix-tests" {
          nativeBuildInputs = [ (pkgs.python312.withPackages (ps: [ ps.pytest ps.etcd3 ps.psutil ps.dbus-next ])) ];
        } ''
          PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python PYTHONPATH=${./src} pytest -q ${./tests}
          touch $out
        '';
        vm = pkgs.nixosTest (import ./tests/vm.nix { inherit pkgs; });
        existing = pkgs.nixosTest (import ./tests/existing.nix { inherit pkgs nixpkgs; });
        installerDirect = pkgs.nixosTest (import ./tests/install-direct.nix { inherit pkgs nixpkgs; });
        installerZfs = pkgs.nixosTest (import ./tests/install-zfs.nix { inherit pkgs nixpkgs; });
        deploy = pkgs.nixosTest (import ./tests/deploy.nix { inherit pkgs; });
        etcdIntegration = pkgs.runCommand "hanix-etcd-integration" {
          nativeBuildInputs = [ pkgs.etcd pkgs.openssl ];
          python = pkgs.python312.withPackages (ps: [ ps.etcd3 ]);
        } ''
          data=$(mktemp -d)
          trap 'kill "$etcd_pid" 2>/dev/null || true; rm -rf "$data"' EXIT
          etcd --name hanix-test --data-dir "$data" \
            --listen-client-urls http://127.0.0.1:2379 \
            --advertise-client-urls http://127.0.0.1:2379 \
            --listen-peer-urls http://127.0.0.1:2380 \
            --initial-advertise-peer-urls http://127.0.0.1:2380 \
            --initial-cluster hanix-test=http://127.0.0.1:2380 \
            --initial-cluster-state new >/dev/null 2>&1 &
          etcd_pid=$!
          for attempt in $(seq 1 30); do
            if PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python PYTHONPATH=${./src} "$python/bin/python" -c 'import etcd3; etcd3.client(host="127.0.0.1").status()' 2>/dev/null; then
              break
            fi
            sleep 1
          done
          PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python PYTHONPATH=${./src} "$python/bin/python" - <<'PY'
          import etcd3
          import threading
          import time
          from hanix.etcd import EtcdClient, EtcdEndpoint, EtcdError

          client = EtcdClient((EtcdEndpoint("127.0.0.1", 1), EtcdEndpoint("127.0.0.1")))
          client.connect()
          lease = client.grant_lease(30)
          client.renew_lease(lease)
          client.put("/hanix/v1/nodes/node-a/session/old", "old", lease=lease)
          assert client.get("/hanix/v1/nodes/node-a/session/old") == b"old"
          assert client.compare_and_swap("/hanix/v1/integration", 0, "one")
          assert not client.compare_and_swap("/hanix/v1/integration", 0, "two")
          assignment_lease = client.grant_lease(30)
          client.put("/hanix/v1/leadership/controller", "assignment-leader", lease=assignment_lease)
          assignment_value = '{"instance":"web","generation":1}'
          assert client.replace_assignment_if_leader(
              "/hanix/v1/assignments/web", None, assignment_value,
              "/hanix/v1/owners/web", "assignment-leader", assignment_lease,
          )
          assert client.get("/hanix/v1/owners/web") == assignment_value.encode()
          assert not client.replace_assignment_if_leader(
              "/hanix/v1/assignments/web", b"stale", "{}",
              "/hanix/v1/owners/web", "assignment-leader", assignment_lease,
          )
          assert not client.replace_assignment_if_leader(
              "/hanix/v1/assignments/web", assignment_value.encode(), "{}",
              "/hanix/v1/owners/web", "former-leader", assignment_lease,
          )
          client.revoke_lease(assignment_lease)
          assert client.get("/hanix/v1/assignments/web") is None
          assert client.get("/hanix/v1/owners/web") == assignment_value.encode()
          received = []
          def consume():
              received.append(next(client.watch("/hanix/v1/watch/")))
          watcher = threading.Thread(target=consume)
          watcher.start()
          time.sleep(0.5)
          client.put("/hanix/v1/watch/event", "observed")
          watcher.join(5)
          assert received
          from hanix.operation import DeploymentOperation, EtcdOperationStore
          operations = EtcdOperationStore(client)
          operation = DeploymentOperation("integration-op", "node-a", "a" * 40, None, "/nix/store/base", "t1", "t1", "queued")
          operations.save(operation)
          assert operations.get("integration-op") == operation
          from hanix.leader import LeaderElector
          leader = LeaderElector(client, "controller-a", "session-a")
          contender = LeaderElector(client, "controller-b", "session-b")
          assert leader.acquire()
          assert not contender.acquire()
          owner_key = "/hanix/v1/owners/removed-app"
          owner_value = '{"instance":"removed-app","generation":8}'
          client.put(owner_key, owner_value)
          assert client.delete_owner_if_leader(
              owner_key, owner_value.encode(), leader.session_id
          )
          assert client.get(owner_key) is None
          client.put(owner_key, owner_value)
          assert not client.delete_owner_if_leader(
              owner_key, owner_value.encode(), "former-leader"
          )
          assert client.get(owner_key) == owner_value.encode()
          leader.renew()
          assert client.compare_and_swap("/hanix/v1/leadership/controller", 1, "session-b")
          try:
              leader.renew()
          except RuntimeError:
              pass
          else:
              raise AssertionError("former leader renewed after losing ownership")
          client.revoke_lease(lease)
          assert client.get("/hanix/v1/nodes/node-a/session/old") is None
          client.close()
          PY
          openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 1 -subj /CN=hanix-ca >/dev/null 2>&1
          openssl req -newkey rsa:2048 -nodes -keyout server.key -out server.csr -subj /CN=localhost >/dev/null 2>&1
          printf 'subjectAltName=IP:127.0.0.1\n' > server.ext
          openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out server.crt -days 1 -extfile server.ext >/dev/null 2>&1
          openssl req -newkey rsa:2048 -nodes -keyout client.key -out client.csr -subj /CN=node-a >/dev/null 2>&1
          openssl x509 -req -in client.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out client.crt -days 1 >/dev/null 2>&1
          tls_data=$(mktemp -d)
          etcd --name hanix-tls --data-dir "$tls_data" \
            --listen-client-urls https://127.0.0.1:2381 \
            --advertise-client-urls https://127.0.0.1:2381 \
            --listen-peer-urls http://127.0.0.1:2382 \
            --initial-advertise-peer-urls http://127.0.0.1:2382 \
            --initial-cluster hanix-tls=http://127.0.0.1:2382 \
            --cert-file "$PWD/server.crt" --key-file "$PWD/server.key" \
            --trusted-ca-file "$PWD/ca.crt" --client-cert-auth >/dev/null 2>&1 &
          tls_pid=$!
          sleep 2
          PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python PYTHONPATH=${./src} "$python/bin/python" - <<'PY'
          from hanix.etcd import EtcdClient, EtcdEndpoint, EtcdError
          client = EtcdClient(
              (EtcdEndpoint("127.0.0.1", 2381),),
              ca_cert="ca.crt", cert_cert="client.crt", cert_key="client.key",
          )
          client.connect()
          assert client.compare_and_swap("/hanix/v1/tls", 0, "verified")
          client.close()
          try:
              EtcdClient((EtcdEndpoint("127.0.0.1"),), ca_cert="/missing/ca").connect()
          except EtcdError:
              pass
          else:
              raise AssertionError("invalid TLS configuration must fail closed")
          PY
          kill "$tls_pid"
          rm -rf "$tls_data"
          touch $out
        '';
        membership = pkgs.runCommand "hanix-etcd-membership" { } ''
          test -n "${builtins.head ((nixpkgs.lib.nixosSystem {
          system = pkgs.system;
          modules = [
            ./nix/modules/etcd.nix
            {
              services.hanix.etcd = {
                enable = true;
                name = "member-a";
                initialCluster = "member-a=http://127.0.0.1:2380";
                initialState = "new";
                clientUrl = "http://127.0.0.1:2379";
                peerUrl = "http://127.0.0.1:2380";
              };
            }
          ];
        }).config.systemd.services.hanix-etcd.serviceConfig.ExecStart)}"
          touch $out
        '';
        membershipVm = pkgs.nixosTest (import ./tests/etcd.nix { inherit pkgs; });
        systemdVm = pkgs.nixosTest (import ./tests/systemd.nix { inherit pkgs; });
        agentVm = pkgs.nixosTest (import ./tests/agent.nix { inherit pkgs; });
        haVm = pkgs.nixosTest (import ./tests/ha.nix { inherit pkgs hanixPackage; });
        fleetVm = pkgs.nixosTest (import ./tests/fleet.nix { inherit pkgs; });
        appContract = pkgs.runCommand "hanix-app-contract" { } ''
          test -n "${toString ((nixpkgs.lib.nixosSystem {
            system = pkgs.system;
            modules = [ (import ./nix/modules/application.nix { name = "example"; }) { services.hanix.hanixapp.example = {
              enabled = true; mainUnit = "example.service"; port = 8080;
              web.enable = true; web.domain = "example.test";
            }; } ];
          }).config.services.hanix.hanixapp.example.port)}"
          touch $out
        '';
        nfsProvider = let
          nfsExports = (nixpkgs.lib.nixosSystem {
            system = pkgs.system;
            modules = [ ./nix/modules/nfs.nix { services.hanix.nfsProvider = {
              enable = true; exportPath = "/srv/hanix/data";
              authorizedClients = [ "client" ]; providerNode = "node-a";
            }; } ];
          }).config.services.nfs.server.exports;
        in pkgs.runCommand "hanix-nfs-provider-contract" { } ''
          case "${nfsExports}" in *root_squash*) ;; *) exit 1 ;; esac
          case "${nfsExports}" in *"/srv/hanix/data"*) ;; *) exit 1 ;; esac
          touch $out
        '';
        nfsVm = pkgs.nixosTest (import ./tests/nfs.nix { inherit pkgs; });
        storageVm = pkgs.nixosTest (import ./tests/storage.nix { inherit pkgs; });
        recoveryAudit = pkgs.runCommand "hanix-recovery-audit" { } ''
          ! ${pkgs.ripgrep}/bin/rg -n '(file:|path:|/home/|/mnt/|forgejo)' ${./flake.nix}
          test -s ${./RECOVERY.md}
          touch $out
        '';
      });
    };
}
