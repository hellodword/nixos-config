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
  bootVeto = "${pkgs.python3}/bin/python3 ${../../scripts/network}/boot_veto.py --nft ${pkgs.nftables}/bin/nft";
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
  control = pkgs.writeShellApplication {
    name = "network-lockdown";
    runtimeInputs = [
      mullvad
    ];
    text = ''
      export MULLVAD_RPC_SOCKET_PATH=${controlEnvironment.MULLVAD_RPC_SOCKET_PATH}
      case "''${1:-status}" in
        status) mullvad status; mullvad lockdown-mode get ;;
        disconnect|connect) exec /run/current-system/sw/bin/network-policy lockdown "$1" ;;
        *) echo 'Usage: sudo network-lockdown [status|disconnect|connect]' >&2; exit 2 ;;
      esac
    '';
  };
in
{
  imports = [ ../core/reserved-ports.nix ];
  config = lib.mkIf (config.site.network.enable or false) {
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
      content = ''
        chain input {
          type filter hook input priority 5; policy drop;
          iifname "lo" accept
          meta nfproto ipv4 udp sport 67 udp dport 68 accept
          ip6 saddr fe80::/10 ip6 daddr fe80::/10 udp sport 547 udp dport 546 accept
          ip6 hoplimit 255 icmpv6 type { nd-router-advert, nd-neighbor-solicit, nd-neighbor-advert, nd-redirect } accept
          ip6 saddr { ::, fe80::/10 } icmpv6 type { mld-listener-query, mld-listener-report, mld-listener-done, mld2-listener-report } accept
        }
        chain output {
          type filter hook output priority 5; policy drop;
          oifname "lo" accept
          meta nfproto ipv4 udp sport 68 udp dport 67 accept
          ip6 saddr fe80::/10 ip6 daddr { fe80::/10, ff02::1:2, ff05::1:3 } udp sport 546 udp dport 547 accept
          ip6 hoplimit 255 icmpv6 type { nd-router-solicit, nd-neighbor-solicit, nd-neighbor-advert } accept
          ip6 saddr { ::, fe80::/10 } icmpv6 type { mld-listener-query, mld-listener-report, mld-listener-done, mld2-listener-report } accept
        }
        chain forward {
          type filter hook forward priority 5; policy drop;
        }
      '';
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
          ExecStart = "${pkgs.python3}/bin/python3 ${../../scripts/network}/underlay.py --reconcile-command /run/current-system/sw/bin/network-policy";
          RuntimeDirectory = "site-network-underlay";
          RuntimeDirectoryMode = "0700";
          RuntimeDirectoryPreserve = "yes";
          Restart = "on-failure";
          RestartSec = "2s";
          UMask = "0077";
        };
      };
    };
    environment.systemPackages = [ control ];
  };
}
