{
  inputs,
  pkgs,
  lib,
}:
let
  python = pkgs.python3.withPackages (p: [
    p.dnspython
    p.h2
  ]);
  # Public, deliberately non-secret nixpkgs test CA/keys, never production input.
  certificates = import (pkgs.path + /nixos/tests/nginx/proxyprotocol/snakeoil-certs.nix);
  cert = certificates."*.test.nix".cert;
  tlsCA = certificates.ca.cert;
  key = certificates."*.test.nix".key;
  fixtures = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../fixtures/__init__.py
      ../fixtures/vm_network_fixture.py
      ../fixtures/dns_fixture.py
      ../fixtures/network_fixture.py
    ];
  };
  fixture = "${pkgs.coreutils}/bin/env PYTHONPATH=${fixtures} ${python}/bin/python3 -m fixtures.vm_network_fixture";
  continuousProbes = pkgs.writeText "continuous-probes.json" (
    builtins.toJSON (
      lib.concatMap
        (
          probe:
          map (protocol: probe // { inherit protocol; }) [
            "tcp"
            "udp"
          ]
        )
        [
          {
            host = "192.0.2.30";
            policy = "direct";
            family = "4";
            peer = "192.168.1.10";
          }
          {
            host = "2001:db8:1::30";
            policy = "direct";
            family = "6";
            peer = "2001:db8:10::10";
          }
          {
            host = "198.51.100.30";
            policy = "proxy";
            family = "4";
            peer = "192.168.1.20";
          }
          {
            host = "2001:db8:2::30";
            policy = "proxy";
            family = "6";
            peer = "2001:db8:10::20";
          }
        ]
    )
  );
  continuousFixture = "${fixture} continuous --probes ${continuousProbes}";
  hyConfig = pkgs.writeText "synthetic-hysteria-server.json" (
    builtins.toJSON {
      log.level = "warn";
      dns.servers = [
        {
          type = "udp";
          tag = "fixture";
          server = "127.0.0.1";
          server_port = 15353;
        }
      ];
      inbounds = [
        {
          type = "hysteria2";
          listen = "::";
          listen_port = 4443;
          users = [ { password = "public-test-fixture-only"; } ];
          tls = {
            enabled = true;
            certificate_path = "${cert}";
            key_path = "${key}";
          };
        }
      ];
      outbounds = [
        {
          type = "direct";
          tag = "direct";
        }
      ];
      route = {
        final = "direct";
        default_domain_resolver = "fixture";
      };
    }
  );
  upstreams = base: [
    {
      protocol = "tls";
      address = "192.168.1.20";
      port = base;
      serverName = "dns.test.nix";
    }
    {
      protocol = "https";
      address = "192.168.1.20";
      port = base + 1;
      serverName = "dns.test.nix";
    }
  ];
in
{
  inherit
    python
    cert
    tlsCA
    key
    fixture
    continuousProbes
    continuousFixture
    ;

  mkDefaults =
    {
      extraHosts ? "",
      extraCertificateFiles ? [ ],
      extraPackages ? [ ],
    }:
    {
      imports = [ (import ./background.nix { scenario = "network"; }) ];
      # The receiver samples the client's current delivery window on each probe.
      virtualisation.sharedDirectories.shared.cache = "never";
      virtualisation.memorySize = 1536;
      virtualisation.cores = 2;
      networking.useDHCP = false;
      networking.interfaces.eth0.useDHCP = lib.mkForce false;
      networking.extraHosts = extraHosts;
      security.pki.certificateFiles = [ tlsCA ] ++ extraCertificateFiles;
      environment.systemPackages = [
        pkgs.conntrack-tools
        pkgs.curl
        pkgs.dig
        pkgs.nftables
        pkgs.wireguard-tools
        python
      ]
      ++ extraPackages;
    };

  baseClient = {
    virtualisation = {
      vlans = [
        1
        3
      ];
      emptyDiskImages = lib.mkDefault [ 512 ];
      fileSystems."/persist" = {
        device = "/dev/vdb";
        fsType = "ext4";
        autoFormat = true;
        neededForBoot = true;
      };
    };
    networking.interfaces.eth2 = {
      ipv4.addresses = lib.mkForce [ ];
      ipv6.addresses = lib.mkForce [ ];
    };
    imports = [
      ../fixtures/vm-sops.nix
      ../../profiles/laptop/persistence.nix
      ../../modules/network
      ../../modules/network/connections.nix
    ];
    _module.args.userName = "desktop";
    services.tailscale.enable = true;
    site.connections.enable = true;
    site.network.localAccess.enable = true;
    systemd.services.host-observer = {
      wantedBy = [ "multi-user.target" ];
      after = [ "network.target" ];
      serviceConfig.ExecStart = "${fixture} host";
    };
    users.users.desktop = {
      isNormalUser = true;
      uid = 1000;
    };
    security.sudo-rs.extraRules = [
      {
        users = [ "desktop" ];
        # Allow the non-interactive probe and the direct launcher only.
        commands =
          map
            (command: {
              inherit command;
              options = [ "NOPASSWD" ];
            })
            [
              "/run/current-system/sw/bin/true"
              "${import ../../nix/mullvad.nix { inherit pkgs; }}/bin/mullvad-exclude"
            ];
      }
    ];
    networking.interfaces.eth1 = {
      ipv4.addresses = lib.mkForce [ ];
      ipv6.addresses = lib.mkForce [ ];
    };
    networking.networkmanager = {
      unmanaged = [
        "interface-name:eth0"
        "interface-name:eth2"
      ];
      # This link uses the declared static profile; the fixture has no DHCP server.
      settings.main.no-auto-default = "eth1";
      ensureProfiles.profiles.underlay = {
        connection = {
          id = "underlay";
          uuid = "4279ef70-b90f-41e2-ae23-472c61e58a68";
          type = "ethernet";
          interface-name = "eth1";
        };
        ipv4 = {
          method = "manual";
          address1 = "192.168.1.10/24,192.168.1.20";
          route1 = "192.0.2.0/24,192.168.1.30";
          route2 = "198.51.100.0/24,192.168.1.30";
        };
        ipv6 = {
          method = "manual";
          address1 = "2001:db8:10::10/64,2001:db8:10::20";
          route1 = "2001:db8:1::/64,2001:db8:10::30";
          route2 = "2001:db8:2::/64,2001:db8:10::30";
        };
      };
    };
    site.network = {
      enable = true;
      ipv6.mode = "underlay";
      purposeRouting.enable = true;
      clash.enable = true;
      exclude = {
        dns = [ "tls://dns.test.nix:24003" ];
        bootstrap = [ "192.168.1.20" ];
      };
      providerFile = "/run/provider.json";
      directNetworks = [
        "192.0.2.30/32"
        "2001:db8:1::30/128"
      ];
      dnsPolicy = {
        caStore = "${tlsCA}";
        groups = {
          cn.upstreams = upstreams 24001;
          global.upstreams = upstreams 24003;
        };
      };
      routeFragments = {
        "20-private.json".rules = [ ];
        "40-fixture.json".rules = [
          {
            domain_suffix = "direct.test";
            outbound = "direct";
          }
          {
            domain_suffix = "blocked.test";
            action = "reject";
          }
        ];
      };
    };
    systemd.services.continuous = {
      wantedBy = [ "sysinit.target" ];
      after = [ "local-fs.target" ];
      before = [
        "network-pre.target"
        "sysinit.target"
      ];
      unitConfig.DefaultDependencies = false;
      serviceConfig = {
        User = "desktop";
        RuntimeDirectory = "continuous";
        ExecStart = continuousFixture;
      };
    };
  };

  baseUpstream = {
    networking.firewall.enable = false;
    # The proxy's WireGuard endpoint follows the default physical interface.
    networking.defaultGateway = {
      address = "192.168.1.30";
      interface = "eth1";
    };
    networking.interfaces.eth1 = {
      ipv4.addresses = lib.mkForce [
        {
          address = "192.168.1.20";
          prefixLength = 24;
        }
        {
          address = "203.0.113.20";
          prefixLength = 32;
        }
      ];
      ipv4.routes =
        map
          (address: {
            inherit address;
            prefixLength = 24;
            via = "192.168.1.30";
          })
          [
            "192.0.2.0"
            "198.51.100.0"
          ];
      ipv6.addresses = lib.mkForce [
        {
          address = "2001:db8:10::20";
          prefixLength = 64;
        }
      ];
      ipv6.routes =
        map
          (address: {
            inherit address;
            prefixLength = 64;
            via = "2001:db8:10::30";
          })
          [
            "2001:db8:1::"
            "2001:db8:2::"
          ];
    };
    systemd.services.dns-fixture = {
      wantedBy = [ "multi-user.target" ];
      after = [ "network.target" ];
      serviceConfig.ExecStart = "${fixture} dns --cert ${cert} --key ${key}";
    };
    systemd.services.proxy = {
      wantedBy = [ "multi-user.target" ];
      after = [
        "network.target"
        "dns-fixture.service"
      ];
      preStart = ''
        if ! test -e /run/proxy.json; then cp ${hyConfig} /run/proxy.json; fi
      '';
      serviceConfig.ExecStart = "${pkgs.sing-box}/bin/sing-box run -c /run/proxy.json";
    };
  };

  baseTarget = {
    networking.firewall.enable = false;
    networking.interfaces.eth1 = {
      ipv4.addresses = lib.mkForce (
        map
          (address: {
            inherit address;
            prefixLength = if address == "192.168.1.30" then 24 else 32;
          })
          [
            "192.168.1.30"
            "192.0.2.30"
            "198.51.100.30"
          ]
      );
      ipv6.addresses = lib.mkForce (
        map
          (address: {
            inherit address;
            prefixLength = 64;
          })
          [
            "2001:db8:10::30"
            "2001:db8:1::30"
            "2001:db8:2::30"
          ]
      );
    };
    systemd.services.observer = {
      wantedBy = [ "multi-user.target" ];
      after = [ "network.target" ];
      serviceConfig.ExecStart = "${fixture} target --cert ${cert} --key ${key}";
    };
  };
}
