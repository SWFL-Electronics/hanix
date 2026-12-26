{ pkgs, ... }:

let
  python = pkgs.python312.withPackages (ps: [ ps.dbus-next ]);
  check = pkgs.writeText "hanix-systemd-check.py" ''
    import asyncio
    from dbus_next.aio import MessageBus
    from dbus_next.constants import BusType
    from hanix.systemd import DbusSystemdBackend, SystemdAdapter, SystemdError

    async def check():
        backend = DbusSystemdBackend(MessageBus(bus_type=BusType.SYSTEM))
        await backend.connect()
        adapter = SystemdAdapter(
            {"hanix-dbus-fixture.service", "hanix-dbus-failed-fixture.service"},
            backend,
        )
        state = await adapter.state("hanix-dbus-fixture.service")
        assert state.active == "active"
        await adapter.stop("hanix-dbus-fixture.service")
        state = await adapter.state("hanix-dbus-fixture.service")
        assert state.active == "inactive"
        await adapter.start("hanix-dbus-fixture.service")
        state = await adapter.state("hanix-dbus-fixture.service")
        assert state.active == "active"
        try:
            await adapter.start("sshd.service")
            raise AssertionError("undeclared unit was accepted")
        except SystemdError:
            pass
        await adapter.start("hanix-dbus-failed-fixture.service")
        for _ in range(20):
            failed = await adapter.state("hanix-dbus-failed-fixture.service")
            if failed.active == "failed":
                break
            await asyncio.sleep(0.1)
        assert failed.active == "failed"
        assert failed.result == "exit-code"
        await adapter.reset_failed("hanix-dbus-failed-fixture.service")
        await adapter.start("hanix-dbus-failed-fixture.service")
        for _ in range(20):
            retried = await adapter.state("hanix-dbus-failed-fixture.service")
            if retried.active == "failed":
                break
            await asyncio.sleep(0.1)
        assert retried.active == "failed"

    asyncio.run(check())
  '';
in
{
  name = "hanix-systemd-dbus";
  nodes.machine = { ... }: {
    environment.systemPackages = [ python ];
    environment.variables.PYTHONPATH = "${../src}";
    systemd.services.hanix-dbus-fixture = {
      description = "HaNix D-Bus fixture";
      wantedBy = [ "multi-user.target" ];
      serviceConfig = {
        ExecStart = "${pkgs.coreutils}/bin/sleep 300";
        Restart = "no";
      };
    };
    systemd.services.hanix-dbus-failed-fixture = {
      serviceConfig = {
        ExecStart = "${pkgs.coreutils}/bin/false";
        Restart = "no";
      };
    };
  };
  testScript = ''
    machine.wait_for_unit("hanix-dbus-fixture.service")
    machine.succeed("${python}/bin/python ${check}")
    machine.succeed("systemctl stop hanix-dbus-fixture.service")
    machine.succeed("systemctl start hanix-dbus-fixture.service")
    machine.wait_for_unit("hanix-dbus-fixture.service")
  '';
}
