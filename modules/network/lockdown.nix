{
  config,
  lib,
  pkgs,
  ...
}:
let
  lockdown = import ../../lib/lockdown.nix;
  mullvad = import ../../nix/mullvad.nix { inherit pkgs; };
  command = "${pkgs.python3}/bin/python3 ${../../scripts/network}/lockdown.py";
  controlEnvironment = {
    MULLVAD_SETTINGS_DIR = "/run/site-network/mullvad";
    MULLVAD_CACHE_DIR = "/run/site-network/mullvad-cache";
    MULLVAD_RPC_SOCKET_PATH = "/run/site-network-control/mullvad.sock";
  };
  python = pkgs.python3.withPackages (p: [ p.dnspython ]);
  bootVeto = "${python}/bin/python3 ${../../scripts/network}/boot_veto.py --nft ${pkgs.nftables}/bin/nft";
  vetoRulesets = lockdown.bootVetoRulesets {
    tailscale = config.services.tailscale.enable;
    tailscaleInterface = config.services.tailscale.interfaceName;
  };
  restoreBootVeto = pkgs.writeShellScript "restore-site-boot-veto" ''
    set -eu
    state=/run/site-network-policy/veto-state.nft
    if [ ! -L /run/site-network-policy ] && [ -f "$state" ] && [ ! -L "$state" ]; then
      exec ${pkgs.nftables}/bin/nft -f "$state"
    fi
  '';
  dropBootVeto = pkgs.writeShellScript "drop-site-boot-veto" ''
    set -eu
    exec ${bootVeto} downgrade-lock
  '';
  tools = [
    pkgs.iproute2
    pkgs.wireguard-tools
    pkgs.nftables
    pkgs.procps
    mullvad
  ];
in
{
  imports = [ ../core/reserved-ports.nix ];
  options.site.network.dropBootVeto = lib.mkOption {
    type = lib.types.path;
    internal = true;
    readOnly = true;
  };
  config = lib.mkIf (config.site.network.enable or false) {
    site.network.dropBootVeto = dropBootVeto;
    environment.etc = {
      "site-network/veto/closed.nft".text = vetoRulesets.closed;
      "site-network/veto/lock.nft".text = vetoRulesets.lock;
      "site-network/veto/protect.nft".text = vetoRulesets.protect;
    };
    site.reservedPorts = [ lockdown.peer.port ];
    networking.firewall = {
      enable = true;
      checkReversePath = "loose";
    };
    networking.nftables = {
      enable = true;
      flushRuleset = false;
    };
    services.mullvad-vpn = {
      enable = true;
      package = mullvad;
      enableEarlyBootBlocking = false;
      enableExcludeWrapper = false;
      gui.enable = false;
    };
    boot.kernelModules = [
      "wireguard"
    ];
    networking.nftables.tables.site_boot_veto = {
      family = "inet";
      content = vetoRulesets.closedChains;
    };
    networking.nftables.tables.site-source-guard = {
      family = "inet";
      content = ''
        chain prerouting {
          type filter hook prerouting priority -148; policy accept;
          ct direction reply ct mark ${lockdown.ctMark} meta mark set ${lockdown.mark}
        }
        chain output {
          type filter hook output priority -1; policy accept;
          # UDP sockets can reuse a tuple whose conntrack entry outlives its
          # excluded sender. Authorize each original packet by its current mark.
          meta l4proto udp ct direction original ct mark ${lockdown.ctMark} meta mark != { ${lockdown.mark}, 0x80000 } ct mark set 0
        }
        chain postrouting {
          type filter hook postrouting priority 200; policy accept;
          oifname != { "lo", "${lockdown.interface}" } ip saddr ${lockdown.peer.clientIPv4} counter drop
          oifname != { "lo", "${lockdown.interface}" } ip6 saddr ${lockdown.peer.clientIPv6} counter drop
        }
      '';
    };
    systemd.services = {
      nftables.serviceConfig = {
        ExecStartPost = lib.mkAfter [ restoreBootVeto ];
        ExecReload = lib.mkAfter [ restoreBootVeto ];
      };
      mullvad-daemon = {
        environment = controlEnvironment;
        requires = [ "site-network-prepare.service" ];
        after = [ "site-network-prepare.service" ];
        serviceConfig = {
          ExecStopPost = [ "${dropBootVeto}" ];
          LogRateLimitIntervalSec = 0;
          RuntimeDirectory = "site-network-control";
          RuntimeDirectoryMode = "0700";
          UMask = "0077";
        };
      };
      site-network-prepare = {
        description = "Create local peer identity and seed protected first-start settings";
        after = [ "local-fs.target" ];
        before = [
          "mullvad-daemon.service"
          "shutdown.target"
        ];
        conflicts = [ "shutdown.target" ];
        unitConfig.DefaultDependencies = false;
        path = tools;
        serviceConfig = {
          Type = "oneshot";
          RuntimeDirectory = "site-network";
          RuntimeDirectoryMode = "0700";
          RuntimeDirectoryPreserve = "yes";
          ExecStart = "${command} prepare";
          UMask = "0077";
        };
      };
      site-network-routing = {
        description = "Capture ordinary traffic in the protected tunnel";
        wantedBy = [ "multi-user.target" ];
        requires = [ "site-network-prepare.service" ];
        after = [
          "site-network-prepare.service"
          "nftables.service"
        ];
        before = [ "sing-box.service" ];
        path = tools;
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          RuntimeDirectory = "site-network-routing";
          RuntimeDirectoryMode = "0700";
          ExecStart = "${command} start";
          ExecStopPost = [
            "${dropBootVeto}"
            "${command} stop"
          ];
          UMask = "0077";
        };
      };
      site-network-connect = {
        description = "Connect Mullvad to the local sing-box peer";
        wantedBy = [ "multi-user.target" ];
        # Configure the peer even while proxy credentials are being supplied.
        # Mullvad retries the protected tunnel until the receiver is ready.
        requires = [ "mullvad-daemon.service" ];
        after = [
          "mullvad-daemon.service"
          "site-network-address-family.service"
        ];
        environment = controlEnvironment;
        path = tools;
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "${command} connect";
          ExecStartPost = "${pkgs.systemd}/bin/systemctl --no-block start site-network-veto-reconcile.service";
          Restart = "on-failure";
          RestartSec = "5s";
          UMask = "0077";
        };
      };
      site-network-underlay = {
        description = "Refresh excluded proxy bindings on physical route/address changes";
        wantedBy = [ "multi-user.target" ];
        requires = [ "site-network-policy.service" ];
        after = [
          "network.target"
          "site-network-policy.service"
          "site-network-routing.service"
          "mullvad-daemon.service"
        ];
        environment = controlEnvironment;
        path = [ pkgs.iproute2 ];
        serviceConfig = {
          Type = "notify";
          NotifyAccess = "main";
          ExecStart = "${pkgs.python3}/bin/python3 ${../../scripts/network}/underlay.py --reconcile-command ${config.site.network.runtimeCommand}";
          RuntimeDirectory = "site-network-underlay";
          RuntimeDirectoryMode = "0700";
          RuntimeDirectoryPreserve = "yes";
          Restart = "on-failure";
          RestartSec = "2s";
          UMask = "0077";
        };
      };
    };
  };
}
