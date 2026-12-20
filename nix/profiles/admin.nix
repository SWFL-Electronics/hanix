{ config, lib, ... }:

let
  cfg = config.hanix.admin;
in
{
  options.hanix.admin.publicKey = lib.mkOption {
    type = lib.types.nullOr lib.types.str;
    default = null;
    description = "Administrator public key supplied by the private fleet.";
  };

  config = {
    users.users.moss = {
      isNormalUser = true;
      extraGroups = [ "wheel" ];
      openssh.authorizedKeys.keys = lib.optional (cfg.publicKey != null) cfg.publicKey;
    };
    security.sudo.extraRules = [
      {
        users = [ "moss" ];
        commands = [ { command = "ALL"; options = [ "NOPASSWD" ]; } ];
      }
    ];
    services.openssh.enable = true;
    services.openssh.settings = {
      PasswordAuthentication = false;
      PermitRootLogin = "no";
    };
  };
}
