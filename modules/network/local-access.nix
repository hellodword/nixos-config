{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.site.network;
  lockdown = import ../../lib/lockdown.nix;
  network = config.site.network.enable or false;
  firewall = config.networking.firewall;
  private4 = "10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16";
  native4 = [
    "10.0.0.0/8"
    "172.16.0.0/12"
    "192.168.0.0/16"
    "224.0.0.0/4"
    "255.255.255.255/32"
  ];
  tailnet = config.services.tailscale;
  ports =
    settings: protocol:
    map toString settings."allowed${protocol}Ports"
    ++ map (r: "${toString r.from}-${toString r.to}") settings."allowed${protocol}PortRanges";
  publicRules =
    destination: verdict:
    lib.concatStrings (
      lib.mapAttrsToList (
        interface: settings:
        lib.concatMapStrings
          (
            protocol:
            let
              values = ports settings protocol;
            in
            lib.optionalString (values != [ ]) ''
              ${
                lib.optionalString (interface != "default") "iifname ${builtins.toJSON interface}"
              } meta l4proto ${lib.toLower protocol} ${destination} { ${lib.concatStringsSep ", " values} } ${verdict}
            ''
          )
          [
            "TCP"
            "UDP"
          ]
      ) firewall.allInterfaces
    );
  # A wildcard UDP server chooses its source during the first route lookup,
  # before OUTPUT can recover the incoming connection's mark.
  udpPorts = lib.unique (
    lib.concatMap (settings: ports settings "UDP") (lib.attrValues firewall.allInterfaces)
  );
  clearRoutes = ''
    clear_priority() {
      local family="$1" pref="$2" err
      while true; do
        if err="$(ip "$family" rule del pref "$pref" protocol 99 2>&1)"; then
          continue
        fi
        case "$err" in
          *"No such file or directory"*) break ;;
          *)
            printf '%s\n' "$err" >&2
            return 1
            ;;
        esac
      done
    }
    for pref in 88 89 92 96; do
      clear_priority -4 "$pref"
    done
    clear_priority -6 96
  '';
  addRoutes = ''
    # The local WireGuard peer is an internal DNS endpoint, not a LAN host.
    ip -4 rule add pref 88 to ${lockdown.peer.gatewayIPv4} lookup ${toString lockdown.table} protocol 99
    ip -4 rule add pref 89 to ${lockdown.peer.gatewayIPv4} unreachable protocol 99
    ${lib.concatMapStringsSep "\n" (
      prefix: "ip -4 rule add pref 92 to ${prefix} lookup main protocol 99"
    ) native4}
    ${lib.concatMapStringsSep "\n"
      (
        family:
        lib.concatMapStringsSep "\n" (
          port: "ip ${family} rule add pref 96 iif lo ipproto udp sport ${port} lookup main protocol 99"
        ) udpPorts
      )
      [
        "-4"
        "-6"
      ]
    }
  '';
  trusted = verdict: ''
    ip saddr { ${private4} } ${verdict}
    meta nfproto ipv4 iifname @docker_bridges ${verdict}
    ${lib.optionalString tailnet.enable ''
      iifname "${tailnet.interfaceName}" ip saddr 100.64.0.0/10 ${verdict}
      iifname "${tailnet.interfaceName}" ip6 saddr fd7a:115c:a1e0::/48 ${verdict}
    ''}
  '';
in
{
  options.site.network.localAccess.enable =
    lib.mkEnableOption "native IPv4 private networks and trusted development-service access";
  config = lib.mkIf cfg.localAccess.enable {
    networking.nftables = {
      enable = true;
      flushRuleset = false;
      tables.site_local_access = {
        family = "inet";
        content = ''
          # Docker's network inventory service populates @docker_bridges with managed
          # non-isolated bridge interfaces (docker0, br-site-direct, and standard Compose bridges).
          set docker_bridges { type ifname; }
          chain admitted {
            ct mark set ${lockdown.ctMark} meta mark set 0x6c6f636c accept
          }
          chain input {
            type filter hook input priority -14; policy accept;
            ${lib.optionalString network ''iifname "${lockdown.interface}" return''}
            meta l4proto { tcp, udp } jump services
          }
          chain services {
            ${trusted "jump admitted"}
            ${publicRules "th dport" "jump admitted"}
          }
          chain published {
            ${trusted "jump admitted"}
            # Public declarations name the host port, before Docker DNAT.
            ${publicRules "ct original proto-dst" "jump admitted"}
            drop
          }
          chain forward {
            type filter hook forward priority -14; policy accept;
            ct direction original ct status dnat oifname @docker_bridges jump published
            ${lib.optionalString network ''
              ip saddr { ${private4} } ip daddr { ${private4}, 224.0.0.0/4, 255.255.255.255 } ct mark set ${lockdown.ctMark}
              ${lib.optionalString tailnet.enable ''iifname "${tailnet.interfaceName}" ip daddr { ${private4} } ct mark set ${lockdown.ctMark}''}
            ''}
          }
          ${lib.optionalString network ''
            chain output {
              type route hook output priority -90; policy accept;
              meta mark 0x80000 return
              ip daddr ${lockdown.peer.gatewayIPv4} return
              ip daddr { ${private4}, 224.0.0.0/4, 255.255.255.255 } ct mark set ${lockdown.ctMark} meta mark set ${lockdown.mark}
              ct direction reply ct mark ${lockdown.ctMark} meta mark set ${lockdown.mark}
            }
          ''}
        '';
      };
    };
    networking.firewall.extraInputRules = ''
      meta mark 0x6c6f636c ct mark ${lockdown.ctMark} accept
    '';
    systemd.services.site-local-routes = lib.mkIf network {
      description = "Native IPv4 private-network and service reply routes";
      wantedBy = [ "multi-user.target" ];
      before = [ "site-network-routing.service" ];
      after = [ "nftables.service" ];
      requires = [ "nftables.service" ];
      partOf = [ "nftables.service" ];
      path = [ pkgs.iproute2 ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        ${clearRoutes}
        ${addRoutes}
      '';
      preStop = clearRoutes;
    };
  };
}
