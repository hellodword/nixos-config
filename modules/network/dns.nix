{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.site.network;
  lockdown = import ../../lib/lockdown.nix;
  resolver4 = cfg.dns.ingressIPv4;
  resolver6 = cfg.dns.ingressIPv6;
  tailnet = config.services.tailscale.enable;
  tailInterface = config.services.tailscale.interfaceName;
  frontPort = toString (cfg.dnsPolicy.frontPort or 5300);
  clientPort = toString (cfg.dnsPolicy.clientPort or 5302);
  internalPorts = lib.concatMapStringsSep ", " toString [
    frontPort
    (cfg.dnsPolicy.bootstrapPort or 5301)
    clientPort
    (cfg.dnsPolicy.allocPort or 5303)
    (cfg.dnsPolicy.controlPort or 5309)
  ];
in
{
  options.site.network.dns = {
    fakeIP.excludeFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Runtime JSONC file with domain and domain_suffix arrays whose DNS answers use real addresses.";
    };
    ingressIPv4 = lib.mkOption {
      type = lib.types.str;
      default = "169.254.53.53";
      internal = true;
      readOnly = true;
    };
    ingressIPv6 = lib.mkOption {
      type = lib.types.str;
      default = "fd53:53:53::53";
      internal = true;
      readOnly = true;
    };
  };
  config = lib.mkIf (cfg.enable or false) {
    networking.interfaces.lo.ipv4.addresses = [
      {
        address = resolver4;
        prefixLength = 32;
      }
    ];
    services.resolved = {
      enable = true;
      settings.Resolve = {
        DNS = [ "127.0.0.1:${clientPort}" ];
        FallbackDNS = [ ];
        Domains = [ "~." ];
        DNSOverTLS = false;
        DNSSEC = false;
        LLMNR = false;
        MulticastDNS = false;
        Cache = false;
      };
    };
    networking.nameservers = lib.mkForce [ ];
    networking.dhcpcd.extraConfig = "nohook resolv.conf";
    # Keep DHCP/RA resolvers out of the policy resolver's routing domains.
    networking.networkmanager.dns = lib.mkIf config.networking.networkmanager.enable (
      lib.mkForce "none"
    );
    networking.nftables.preCheckRuleset = lib.mkAfter ''
      sed -e 's/"sing-box"/0/g' -e 's/"vboxusers"/0/g' -i ruleset.conf
    '';
    networking.nftables.tables.site_dns = {
      family = "inet";
      content = ''
        set docker_bridges { type ifname; }
        chain dns_dnat {
          ${lib.concatMapStringsSep "\n"
            (proto: ''
              ${proto} dport 53 ip daddr ${lockdown.peer.gatewayIPv4} ct mark set ${lockdown.ctMark} meta mark set ${lockdown.mark} dnat ip to 127.0.0.1:${clientPort}
              ${proto} dport 53 ip6 daddr ${lockdown.peer.gatewayIPv6} ct mark set ${lockdown.ctMark} meta mark set ${lockdown.mark} dnat ip6 to [::1]:${clientPort}
            '')
            [
              "tcp"
              "udp"
            ]
          }
          ip daddr { 127.0.0.0/8, ${resolver4}${lib.optionalString tailnet ", 100.100.100.100"} } return
          ip6 daddr { ::1, ${resolver6}${lib.optionalString tailnet ", fd7a:115c:a1e0::53"} } return
          meta nfproto ipv4 ct mark set ${lockdown.ctMark} meta mark set ${lockdown.mark} dnat ip to ${resolver4}
          meta nfproto ipv6 ct mark set ${lockdown.ctMark} meta mark set ${lockdown.mark} dnat ip6 to ${resolver6}
        }
        chain output {
          type nat hook output priority -105; policy accept;
          meta mark { ${lockdown.mark}, 0x80000 } return
          meta l4proto { tcp, udp } th dport 53 jump dns_dnat
        }
        chain prerouting {
          type nat hook prerouting priority -105; policy accept;
          iifname "br-site-direct" ip daddr ${resolver4} meta l4proto { tcp, udp } th dport 53 dnat ip to 169.254.53.54
          iifname "br-site-direct" return
          iifname @docker_bridges meta l4proto { tcp, udp } th dport 53 jump dns_dnat
          ${lib.optionalString tailnet ''iifname "${tailInterface}" meta l4proto { tcp, udp } th dport 53 jump dns_dnat''}
        }
        chain clients {
          iifname "lo" ct mark set ${lockdown.ctMark} accept
          iifname @docker_bridges ct mark set ${lockdown.ctMark} accept
          ${lib.optionalString tailnet ''iifname "${tailInterface}" ct mark set ${lockdown.ctMark} accept''}
          drop
        }
        chain real_dns {
          iifname "lo" meta skuid { 0, "sing-box" } accept
          ${lib.optionalString config.virtualisation.virtualbox.host.enable ''iifname "lo" meta skgid "vboxusers" accept''}
          oifname "lo" meta skuid { 0, "sing-box" } accept
          ${lib.optionalString config.virtualisation.virtualbox.host.enable ''oifname "lo" meta skgid "vboxusers" accept''}
          meta l4proto tcp reject with tcp reset
          reject
        }
        chain local_output {
          type filter hook output priority -20; policy accept;
          # Check the sending socket before loopback delivery detaches it.
          oifname "lo" meta l4proto { tcp, udp } th dport ${frontPort} jump real_dns
        }
        chain input {
          type filter hook input priority -20; policy accept;
          iifname != "lo" meta l4proto { tcp, udp } th dport { ${internalPorts} } drop
          iifname "lo" ct state established,related ip daddr ${resolver4} accept
          iifname "lo" ct state established,related ip6 daddr ${resolver6} accept
          ip daddr ${resolver4} meta l4proto { tcp, udp } th dport 53 jump clients
          ip6 daddr ${resolver6} meta l4proto { tcp, udp } th dport 53 jump clients
          ip daddr ${resolver4} drop
          ip6 daddr ${resolver6} drop
        }
        chain replies {
          oifname "lo" accept
          oifname @docker_bridges accept
          ${lib.optionalString tailnet ''oifname "${tailInterface}" accept''}
          drop
        }
        chain postrouting {
          type filter hook postrouting priority 190; policy accept;
          ip saddr ${resolver4} jump replies
          ip6 saddr ${resolver6} jump replies
        }
      '';
    };
    networking.firewall.extraInputRules = ''
      ip daddr ${resolver4} meta l4proto { tcp, udp } th dport 53 ct mark ${lockdown.ctMark} accept
      ip6 daddr ${resolver6} meta l4proto { tcp, udp } th dport 53 ct mark ${lockdown.ctMark} accept
    '';
    systemd.services.site-dns = {
      description = "DNS policy, client queries and encrypted upstream failover";
      wantedBy = [ "multi-user.target" ];
      after = [
        "network.target"
        "network-addresses-lo.service"
        "site-network-policy.service"
      ];
      requires = [
        "network-addresses-lo.service"
        "site-network-policy.service"
      ];
      partOf = [ "site-network-policy.service" ];
      serviceConfig = import ../../lib/service-hardening.nix // {
        Type = "notify";
        Restart = "on-failure";
        RestartSec = "2s";
        SupplementaryGroups = [ "site-network-policy" ];
        AmbientCapabilities = [ "CAP_NET_BIND_SERVICE" ];
        CapabilityBoundingSet = [ "CAP_NET_BIND_SERVICE" ];
        ExecStart = "${pkgs.dnsdist}/bin/dnsdist --supervised --disable-syslog -C ${cfg.activePolicy}/dnsdist.conf";
        LimitNOFILE = 65536;
      };
    };
    environment.systemPackages = [ pkgs.dig ];
  };
}
