{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.tailscale;
  interface = cfg.interfaceName;
  tailscalePorts = lib.unique (
    lib.optional (cfg.port > 0) cfg.port
    ++ lib.optional (builtins.isInt cfg.relayServerPort && cfg.relayServerPort > 0) cfg.relayServerPort
  );
  lockdown = import ../../lib/lockdown.nix;
  tailscale = pkgs.tailscale.overrideAttrs (old: {
    patches = (old.patches or [ ]) ++ [ ../../nix/patches/tailscale-cgnat-return.patch ];
  });
  wrappedTailscale = pkgs.symlinkJoin {
    name = "${tailscale.name}-excluded";
    inherit (tailscale) pname version meta;
    paths = [ tailscale ];
    postBuild = ''
      ln -sf "${tailscale}/bin/tailscale" "$out/bin/tailscale"
      rm "$out/bin/tailscaled"
      printf '%s\n' \
        '#!${pkgs.runtimeShell}' \
        'if [[ "$(basename "$0")" != "tailscaled" ]]; then' \
        '  exec "${tailscale}/bin/$(basename "$0")" "$@"' \
        'fi' \
        'for arg in "$@"; do' \
        '  if [[ "$arg" == "--cleanup" ]]; then' \
        '    exec ${tailscale}/bin/tailscaled "$@"' \
        '  fi' \
        'done' \
        'exec ${config.services.mullvad-vpn.package}/bin/mullvad-exclude ${pkgs.python3}/bin/python3 ${../../scripts/network}/run_excluded.py ${tailscale}/bin/tailscaled "$@"' \
        > "$out/bin/tailscaled"
      chmod +x "$out/bin/tailscaled"
      "$out/bin/tailscale" up --help >/dev/null
      rm "$out/lib/systemd/system/tailscaled.service"
      substitute \
        "${tailscale}/lib/systemd/system/tailscaled.service" \
        "$out/lib/systemd/system/tailscaled.service" \
        --replace-fail "${tailscale}" "$out"
    '';
  };
  rules = action: ''
    for family in -4 -6; do
      ip "$family" rule ${action} pref 80 fwmark 0x80000/0xff0000 lookup main protocol 99
      ip "$family" rule ${action} pref 81 fwmark 0x80000/0xff0000 unreachable protocol 99
    done
    ip -4 rule ${action} pref 90 to 100.64.0.0/10 lookup 52 protocol 99
    ip -4 rule ${action} pref 91 to 100.64.0.0/10 lookup main suppress_prefixlength 0 protocol 99
    ip -4 rule ${action} pref 93 to 100.64.0.0/10 unreachable protocol 99
    ip -6 rule ${action} pref 90 to fd7a:115c:a1e0::/48 lookup 52 protocol 99
    ip -6 rule ${action} pref 91 to fd7a:115c:a1e0::/48 unreachable protocol 99
  '';
in
{
  imports = [ ../core/reserved-ports.nix ];
  options.site.network.tailscalePorts = lib.mkOption {
    type = lib.types.listOf lib.types.port;
    internal = true;
    readOnly = true;
    default = if cfg.enable then tailscalePorts else [ ];
  };
  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        site.reservedPorts = tailscalePorts;
        systemd.services.tailscaled.restartTriggers = [ config.security.pki.caBundle ];
      }
      (lib.mkIf (config.site.network.enable or false) {
        assertions = [
          {
            assertion = cfg.port > 0;
            message = "Lockdown requires a fixed services.tailscale.port for public UDP admission.";
          }
          {
            assertion = cfg.relayServerPort != 0;
            message = "Lockdown requires a positive services.tailscale.relayServerPort when a port is specified.";
          }
        ];
        services.tailscale.openFirewall = true;
        services.tailscale.package = wrappedTailscale;
        networking.firewall.allowedUDPPorts = tailscalePorts;
        networking.nftables.tables.site-tailnet = {
          family = "inet";
          content = ''
            # Tailnet transport and access to this host stay outside Lockdown.
            # Forwarded Internet connections retain ordinary tunnel protection.
            chain output {
              type route hook output priority -140; policy accept;
              # Mullvad consumes the connection mark. Underlay rerouting uses the socket mark.
              meta mark ${lockdown.mark} ct mark set ${lockdown.ctMark}
              meta mark ${lockdown.mark} socket mark & 0xff0000 == 0x80000 meta mark set 0x80000 return
              oifname "${interface}" ip daddr 100.64.0.0/10 ct mark set ${lockdown.ctMark} meta mark set ${lockdown.mark}
              oifname "${interface}" ip6 daddr fd7a:115c:a1e0::/48 ct mark set ${lockdown.ctMark} meta mark set ${lockdown.mark}
              oifname != { "lo", "${interface}", "${lockdown.interface}" } ip daddr 100.64.0.0/10 ct mark set ${lockdown.ctMark} meta mark set ${lockdown.mark}
            }
            chain prerouting {
              type filter hook prerouting priority -145; policy accept;
              iifname != "${interface}" fib daddr type local udp dport { ${
                lib.concatMapStringsSep ", " toString tailscalePorts
              } } ct mark set ${lockdown.ctMark} meta mark set 0x80000
            }
            chain cgnat_guard {
              type filter hook input priority -16; policy accept;
              udp dport 68 return
              iifname != { "lo", "${interface}" } ip saddr 100.64.0.0/10 ct state { new, invalid } meta mark != 0x80000 drop
            }
            chain input {
              type filter hook input priority -10; policy accept;
              # Classify after routing so exit-node traffic never gains this mark.
              iifname "${interface}" ip saddr 100.64.0.0/10 ct mark set ${lockdown.ctMark}
              iifname "${interface}" ip6 saddr fd7a:115c:a1e0::/48 ct mark set ${lockdown.ctMark}
            }
          '';
        };
        systemd.services.site-tailscale-routes = {
          description = "Route Tailnet addresses before transparent Internet capture";
          before = [ "tailscaled.service" ];
          after = [ "nftables.service" ];
          requires = [ "nftables.service" ];
          partOf = [ "tailscaled.service" ];
          path = [ pkgs.iproute2 ];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
          };
          # Tailscale marks its underlay sockets before their first route lookup.
          # Select the physical source address there, before Mullvad's later SNAT.
          script = rules "add";
          preStop = rules "del";
        };
        systemd.services.tailscaled = {
          requires = [ "site-tailscale-routes.service" ];
          after = [
            "site-tailscale-routes.service"
            "mullvad-daemon.service"
          ];
          startLimitIntervalSec = 0;
          serviceConfig = {
            ProtectControlGroups = false;
            RestartSec = "3s";
          };
        };
      })
    ]
  );
}
