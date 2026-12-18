{ inputs }:
{ pkgs, lib, ... }:
let
  common = import ./network-common.nix {
    inherit inputs pkgs lib;
  };
in
{
  name = "network-overlay";
  globalTimeout = 1800;
  qemu.forceAccel = true;
  node.specialArgs = { inherit inputs; };
  defaults = common.mkDefaults {
    extraHosts = ''
      192.168.1.30 headscale.test.nix
    '';
    extraPackages = [ pkgs.tcpdump ];
  };
  nodes = {
    client = {
      virtualisation.memorySize = lib.mkForce 2048;
      imports = [ common.baseClient ];
      networking.firewall.interfaces.eth2 = {
        allowedTCPPorts = [ 18080 ];
        allowedUDPPorts = [ 18081 ];
      };
      services.tailscale = {
        relayServerPort = 41642;
        useRoutingFeatures = "both";
        extraSetFlags = [
          "--shields-up=false"
          "--advertise-exit-node=true"
          "--snat-subnet-routes=true"
        ];
      };
      systemd.services.tailscaled.environment.TS_DEBUG_DISCO = "true";
      systemd.services.site-network-ipv6-reconcile.postStart = ''
        if test -p /run/ipv6-hotplug-gate; then
          mv /run/ipv6-hotplug-gate /run/ipv6-scan-finished
          read -r -t 120 <>/run/ipv6-scan-finished
        fi
      '';
    };
    peer = {
      virtualisation.vlans = [ 2 ];
      networking.firewall.allowedTCPPorts = [ 18083 ];
      networking.interfaces.eth1.ipv4.addresses = lib.mkForce [
        {
          address = "192.168.2.50";
          prefixLength = 24;
        }
      ];
      networking.interfaces.eth1.ipv6.addresses = lib.mkForce [
        {
          address = "2001:db8:20::50";
          prefixLength = 64;
        }
      ];
      networking.defaultGateway = "192.168.2.20";
      networking.defaultGateway6 = {
        address = "2001:db8:20::20";
        interface = "eth1";
      };
      services.tailscale = {
        enable = true;
        openFirewall = true;
        useRoutingFeatures = "client";
      };
      systemd.services.tailscaled.environment.TS_DEBUG_DISCO = "true";
      systemd.services.tailnet-http = {
        wantedBy = [ "multi-user.target" ];
        serviceConfig.ExecStart = "${common.python}/bin/python3 -m http.server 18083 --bind :: --directory ${pkgs.writeTextDir "tailnet.txt" "tailnet peer"}";
      };
    };
    upstream = {
      imports = [ common.baseUpstream ];
      virtualisation.vlans = [
        1
        2
        3
      ];
      boot.kernel.sysctl."net.ipv4.ip_local_reserved_ports" = "51830";
      boot.kernel.sysctl."net.ipv4.ip_forward" = 1;
      boot.kernel.sysctl."net.ipv6.conf.all.forwarding" = 1;
      networking.interfaces.eth2 = {
        ipv4.addresses = lib.mkForce [
          {
            address = "192.168.2.20";
            prefixLength = 24;
          }
        ];
        ipv6.addresses = lib.mkForce [
          {
            address = "2001:db8:20::20";
            prefixLength = 64;
          }
        ];
      };
      networking.interfaces.eth3 = {
        ipv4.addresses = lib.mkForce [
          {
            address = "100.110.23.2";
            prefixLength = 24;
          }
        ];
        ipv6.addresses = lib.mkForce [ ];
      };
      networking.nftables = {
        enable = true;
        tables.peer-nat = {
          family = "ip";
          content = ''
            chain forward {
              type filter hook forward priority 0; policy accept;
              ct state established,related accept
              iifname "eth1" oifname "eth2" drop
            }
            chain postrouting {
              type nat hook postrouting priority srcnat; policy accept;
              ip saddr 192.168.2.0/24 oifname "eth1" snat to 203.0.113.20
            }
          '';
        };
        tables.peer-ipv6 = {
          family = "ip6";
          content = ''
            chain forward {
              type filter hook forward priority 0; policy accept;
              ct state established,related accept
              iifname "eth1" oifname "eth2" drop
            }
          '';
        };
      };
    };
    target = {
      imports = [ common.baseTarget ];
      # STUN observes the peer after SNAT, on a server outside its router.
      services.headscale = {
        enable = true;
        port = 8080;
        settings = {
          server_url = "https://headscale.test.nix";
          derp = {
            urls = [ ];
            server = {
              enabled = true;
              region_id = 999;
              region_code = "fixture";
              ipv4 = "192.168.1.30";
              ipv6 = "2001:db8:10::30";
              stun_listen_addr = "[::]:3478";
            };
          };
          dns = {
            base_domain = "fixture.ts.net";
            override_local_dns = false;
          };
        };
      };
      services.nginx = {
        enable = true;
        virtualHosts."headscale.test.nix" = {
          onlySSL = true;
          listenAddresses = [
            "192.168.1.30"
            "[2001:db8:10::30]"
          ];
          sslCertificate = common.cert;
          sslCertificateKey = common.key;
          locations."/" = {
            proxyPass = "http://127.0.0.1:8080";
            proxyWebsockets = true;
          };
        };
      };
      environment.systemPackages = [ pkgs.headscale ];
      networking.interfaces.eth1.ipv4.routes = [
        {
          address = "203.0.113.0";
          prefixLength = 24;
          via = "192.168.1.20";
        }
      ];
      networking.interfaces.eth1.ipv6.routes = [
        {
          address = "2001:db8:20::";
          prefixLength = 64;
          via = "2001:db8:10::20";
        }
      ];
    };
  };
  testScript = ''
    import copy
    from datetime import timedelta
    import json
    import re
    import runpy
    import shlex

    runtime = runpy.run_path("${inputs.infra.lib.testing.runtimePy}")
    helpers = runpy.run_path("${./network_common.py}")
    udp_probe_cmd = helpers["udp_probe_cmd"]
    fake_address = helpers["fake_address"]
    explicit_proxy = helpers["explicit_proxy"]
    make_provider = helpers["make_provider"]
    format_provider_text = helpers["format_provider_text"]

    harness = helpers["NetworkHarness"](
        continuous_probes="${common.continuousProbes}",
        client=client,
        peer=peer,
        target=target,
        upstream=upstream,
        runtime=runtime,
        ca_cert="${common.tlsCA}",
    )

    with runtime["scenario"](harness.guests(), harness.default_captures):
        harness.start_infrastructure()
        target.wait_for_unit("headscale.service")
        target.wait_for_open_port(443, addr="192.168.1.30")

        peer.start()
        peer.wait_for_unit("tailscaled.service")
        harness.start_client()
        client.wait_for_unit("multi-user.target")
        client.succeed("test ! -e /run/provider.json")
        harness.proxy_inactive()
        harness.blocked(hold=True)

        provider = make_provider("${common.tlsCA}")
        harness.apply_initial_provider(provider, checks)
        harness.healthy()

        # Real control, STUN, NAT traversal, and DERP relay traffic share this fixture.
        for machine in (client, peer, upstream):
            machine.succeed(
                "systemd-run --unit=tailnet-packets tcpdump -U -ni any -w /run/tailnet.pcap 'udp port 41641 or udp port 3478'"
            )
        client.succeed(
            "nft add table inet tailnet_trace; "
            "nft 'add chain inet tailnet_trace input { type filter hook prerouting priority -301; policy accept; }'; "
            "nft add rule inet tailnet_trace input udp dport 41641 meta nftrace set 1"
        )
        client.succeed("systemd-run --unit=tailnet-trace sh -c '${pkgs.nftables}/bin/nft monitor trace > /run/tailnet-trace.log'")
        target.succeed("headscale users create fixture")
        authkey = target.succeed("headscale preauthkeys -u 1 create --reusable").strip()
        login = "tailscale up --accept-dns=false --login-server https://headscale.test.nix --auth-key " + shlex.quote(authkey)
        client.wait_for_unit("tailscaled.service")
        client.succeed(login + " --advertise-exit-node --snat-subnet-routes=true --shields-up=true")
        client.succeed("systemctl restart tailscaled-set.service")
        peer.succeed(login)
        peer4 = peer.succeed("tailscale ip -4").strip()
        peer6 = peer.succeed("tailscale ip -6").strip()
        public4 = r"203\.0\.113\.20"
        global6 = r"\[2001:db8:20::50\]"
        pong = rf"pong from peer(?:\.fixture\.ts\.net\.?)? \(({re.escape(peer4)}|{re.escape(peer6)})\) via "
        relayed = set()

        def peer_ready(endpoint=f"({public4}|{global6})", *, relay=False):
            options = "--c 1 --until-direct=false" if relay else "--c 10 --until-direct=true"
            expected = r"DERP\(fixture\)" if relay else endpoint + r":[0-9]+"

            def probe(last):
                code, reply = client.execute(f"tailscale ping {options} {peer4} 2>&1")
                assert code in (0, 1), code
                if code == 1 and reply.strip() in ("no matching peer", "unknown peer"):
                    return False
                lines = reply.splitlines()
                assert lines, reply
                result = lines.pop()
                timeout = f'ping "{peer4}" timed out'
                for line in lines:
                    assert line == timeout or re.fullmatch(pong + r"DERP\(fixture\) in \S+", line), line
                if code == 0:
                    if result == timeout:
                        return False
                    assert re.fullmatch(pong + expected + r" in \S+", result), result
                    return True
                if result == "no reply":
                    return False

                # A relay-only path gets the full discovery window once per address family.
                assert not relay and result == "direct connection not established" and any(line != timeout for line in lines), reply
                if not last and endpoint not in relayed:
                    return False
                relayed.add(endpoint)
                checks.expect(False, {public4: "direct4", global6: "direct6"}.get(endpoint, "direct"))
                return True

            try:
                retry(probe, timeout=timedelta(seconds=60 if relay else 90))
            except Exception as error:
                runtime["collect_failure"](
                    error,
                    [
                        (machine, name, command)
                        for machine in (client, peer, upstream)
                        for name, command in (
                            (
                                "tailnet-status",
                                "tailscale status --json; ip -4 rule; ip -6 rule; ip -4 route show table all; ip -6 route show table all; ss -uapn",
                            ),
                            ("tailnet-firewall", "nft list ruleset"),
                            ("tailnet-journal", "journalctl -u tailscaled -n 200 --no-pager"),
                            ("tailnet-packets", "tcpdump -nn -r /run/tailnet.pcap -c 160"),
                        )
                    ]
                    + [(client, "tailnet-trace", "tail -n 240 /run/tailnet-trace.log")],
                )
                raise

        peer_ready()
        client.succeed("ip -4 route get " + peer4 + " | grep 'dev tailscale0'")
        client.succeed("ip -6 route get " + peer6 + " | grep 'dev tailscale0'")

        def tailnet(*, ipv6=True):
            hosts = (peer4, "[" + peer6 + "]") if ipv6 else (peer4,)
            for host in hosts:
                assert (
                    harness.user("curl --noproxy '*' --max-time 8 -sSf http://" + host + ":18083/tailnet.txt").strip()
                    == "tailnet peer"
                )

        tailnet()
        check = json.loads(client.succeed("mullvad-exclude tailscale netcheck --format=json"))
        assert check["PreferredDERP"] == 999, check
        checks.expect(check["UDP"], "udp")
        harness.user("dig +short controlplane.tailscale.com A | grep -Fx 192.0.2.30")
        harness.user("dig +short peer.fixture.ts.net A | grep -Fx " + peer4)
        target.succeed("grep '192.168.1.10 .*GET /key' /var/log/nginx/access.log")

        # Dual-stack Tailscale Exit Node and PeerAPI DNS forwarding.
        client4 = client.succeed("tailscale ip -4").strip()
        peer.succeed(f"curl --noproxy '*' --max-time 6 -fsS http://{client4}:18080/tailnet | grep -Fx {peer4}")
        explicit_proxy(peer, client4)
        nodes = json.loads(target.succeed("headscale nodes list --output json"))
        exit_id = next(node["id"] for node in nodes if client4 in node["ip_addresses"])
        target.succeed(f"headscale nodes approve-routes --identifier {exit_id} --routes 0.0.0.0/0,::/0")
        peer.wait_until_succeeds("tailscale set --accept-dns=true --exit-node=" + client4, timeout=60)
        harness.exit_active = True
        harness.healthy()
        harness.traffic_checkpoint("healthy", start_exit="${common.continuousFixture}")

        def exit_dns():
            for transport in ("", "+tcp"):
                for name in ("exit.direct.test", "exit.proxy.test"):
                    assert fake_address(peer, name, transport=transport) == fake_address(client, name)
            peer.succeed("dig +time=3 +tries=1 exit.blocked.test | grep NXDOMAIN")
            peer.succeed("dig +short client.fixture.ts.net A | grep -Fx " + client4)
            for name, source in (("exit.direct.test", "192.168.1.10"), ("exit.proxy.test", "192.168.1.20")):
                assert peer.succeed(f"curl -4 --noproxy '*' --max-time 8 -sSf http://{name}:18080/exit-domain").strip() == source

        exit_dns()
        harness.check_log(checks, "journalctl --namespace=network -u site-dns-events -o cat --no-pager | "
                          "network-dns-log --name exit.direct.test", "40-fixture.json/rules/0", retry=retry)
        harness.intercepted_dns(peer, "exit.proxy.test", [""], dual=True)

        # Force DERP relay fallback by dropping peer UDP 41641 while keeping control/STUN alive.
        client.succeed(
            "nft add table inet relay_fixture; "
            "nft 'add chain inet relay_fixture output { type filter hook output priority -190; policy accept; }'; "
            "nft add rule inet relay_fixture output udp dport 41641 drop"
        )
        peer.succeed(
            "nft add table inet relay_fixture; "
            "nft 'add chain inet relay_fixture output { type filter hook output priority -190; policy accept; }'; "
            "nft add rule inet relay_fixture output udp dport 41641 drop"
        )
        try:
            peer_ready(relay=True)
            tailnet()
            harness.healthy()
            exit_dns()
        finally:
            client.succeed("nft delete table inet relay_fixture")
            peer.succeed("nft delete table inet relay_fixture")
        peer_ready()
        tailnet()

        def ipv4_healthy(endpoint=f"({public4}|{global6})"):
            client.wait_until_succeeds("network-ipv6 status", timeout=60)
            for machine in (client, peer):
                harness.ipv4_only_node_healthy(machine)
            peer_ready(endpoint)
            tailnet(ipv6=False)
            exit_dns()
            harness.intercepted_dns(peer, "exit.proxy.test", [""])
            harness.traffic_checkpoint("ipv4")

        def hotplug_reconnect():
            client.succeed("mkfifo /run/ipv6-hotplug-gate", "nmcli connection down underlay", "nmcli connection up underlay")
            client.wait_until_succeeds("test -p /run/ipv6-scan-finished", timeout=90)
            try:
                for i in range(4):
                    client.succeed(
                        f"ip link add hotplug{i} type veth peer name veth-peer{i}",
                        f"test $(sysctl -n net.ipv6.conf.veth-peer{i}.disable_ipv6) = 1",
                    )
                client.succeed(
                    "sysctl -qw net.ipv6.conf.hotplug3.disable_ipv6=0",
                    "udevadm settle --timeout=30",
                    "test $(sysctl -n net.ipv6.conf.hotplug3.disable_ipv6) = 0",
                )
            finally:
                client.succeed("echo continue > /run/ipv6-scan-finished", timeout=10)
            client.wait_until_succeeds("test $(sysctl -n net.ipv6.conf.hotplug3.disable_ipv6) = 1", timeout=90)
            for i in range(4):
                client.succeed(f"ip link del hotplug{i}")
            client.succeed("rm /run/ipv6-scan-finished")

        harness.traffic_checkpoint("transition")
        with subtest("Tailscale uses direct UDPv6 across the peer firewall with IPv4-only applications"):
            upstream.succeed(
                "nft add table ip peer_udp_block",
                "nft 'add chain ip peer_udp_block forward { type filter hook forward priority -5; policy accept; }'",
                "nft add rule ip peer_udp_block forward ip saddr 192.168.1.10 ip daddr 192.168.2.50 udp dport 41641 drop",
                "nft add rule ip peer_udp_block forward ip saddr 192.168.2.50 ip daddr 192.168.1.10 udp sport 41641 drop",
            )
            try:
                harness.set_ipv6("underlay")
                hotplug_reconnect()
                ipv4_healthy(global6)
                client.succeed(
                    "test $(sysctl -n net.ipv6.conf.eth1.disable_ipv6) = 0",
                    "test $(sysctl -n net.ipv6.conf.tailscale0.disable_ipv6) = 1",
                )
                assert (
                    harness.user("network-exclude curl --noproxy '*' --max-time 6 -fsS http://198.51.100.30:18080/excluded").strip()
                    == "192.168.1.10"
                )
                connect = (
                    "import errno, socket; s = socket.socket(socket.AF_INET6); s.setblocking(False); "
                    "assert s.connect_ex(('2001:db8:ffff::1', 443)) == errno.ENETUNREACH"
                )
                for prefix in ("", "network-exclude "):
                    harness.user(prefix + "python3 -c " + shlex.quote(connect))
                    origin = "excluded" if prefix else "desktop"
                    harness.user(prefix + "sh -c " + shlex.quote(
                        harness.blocked_http(origin, "[2001:db8:2::30]", timeout=4)
                    ))
                upstream.succeed("systemd-run --unit=underlay-observer ${common.fixture} host --bind 100.110.23.2 2001:db8:20::20")
                upstream.wait_for_open_port(18082, addr="2001:db8:20::20")
                client.succeed("ip address add 100.110.23.1/24 dev eth2")
                try:
                    route = json.loads(client.succeed("ip -j -4 route get 100.110.23.2"))[0]
                    assert (route["dev"], route["prefsrc"], route.get("table", "main")) == ("eth2", "100.110.23.1", "main"), route
                    for prefix in ("", "network-exclude "):
                        assert (
                            harness.user(prefix + "curl --noproxy '*' --max-time 5 -fsS http://100.110.23.2:18080/cgnat").strip()
                            == "100.110.23.1"
                        )
                        harness.user(prefix + udp_probe_cmd("100.110.23.2", 18081, "100.110.23.1"))
                    upstream.succeed("curl --noproxy '*' --max-time 5 -fsS http://192.168.1.10:18080/cgnat | grep -Fx 192.168.1.20")
                    upstream.succeed(udp_probe_cmd("192.168.1.10", 18081, "192.168.1.20"))
                    harness.blocked_ingress(upstream, "100.110.23.2", "100.110.23.1", 18080, path="/cgnat")
                    harness.blocked_ingress(upstream, "100.110.23.2", "100.110.23.1", 18081, udp=True)
                    harness.audit_ingress()
                    client.fail("ip -4 route get 100.110.24.2")
                finally:
                    client.succeed("ip address del 100.110.23.1/24 dev eth2")
            finally:
                upstream.succeed("nft delete table ip peer_udp_block")

        harness.traffic_checkpoint("transition")
        with subtest("Off-link TCP and UDP replies reach marked IPv6 sockets while Mullvad is disconnected"):
            offline = harness.disconnect("network-lockdown disconnect")
            harness.disconnected(checks)
            harness.proxy_inactive()
            peer_ready()
            tailnet(ipv6=False)
            peer.succeed(f"curl --noproxy '*' --max-time 6 -fsS http://{client4}:18080/tailnet | grep -Fx {peer4}")
            harness.blocked(hold=True)
            client.fail("ip -6 route get 2001:db8:20::20")
            harness.opaque_egress("2001:db8:20::20", {"2001:db8:10::10"}, tailscale_socket=True)
            harness.reconnect("network-lockdown connect", offline)
            ipv4_healthy()

        harness.traffic_checkpoint("transition")
        with subtest("Tailscale uses direct public IPv4 through SNAT with physical IPv6 disabled"):
            harness.set_ipv6("off")
            client.succeed("test $(sysctl -n net.ipv6.conf.eth1.disable_ipv6) = 1")
            ipv4_healthy(public4)

        harness.traffic_checkpoint("transition")
        client.succeed("network-policy apply; systemctl reload nftables; systemctl restart site-dns sing-box site-network-connect")
        client.wait_until_succeeds("network-ipv6 status", timeout=60)
        ipv4_healthy(public4)

        harness.traffic_checkpoint("transition")
        with subtest("IPv4-only mode covers interfaces added after a reconnect scan"):
            hotplug_reconnect()
        client.wait_until_succeeds("network-ipv6 status", timeout=90)
        ipv4_healthy(public4)

        harness.set_ipv6("on")
        harness.healthy()
        fake_address(client, "web.proxy.test", "AAAA")

        # Upstream proxy loss preserves Tailnet and direct exit traffic while failing proxy exit traffic.
        upstream.succeed("systemctl stop proxy")
        try:
            tailnet()
            harness.user(harness.blocked_http("desktop", "198.51.100.30", errors=(28, 52)))
            assert harness.http("192.0.2.30") == "192.168.1.10"
            peer.succeed(harness.blocked_http("exit", "198.51.100.30", errors=(28, 52)))
            assert peer.succeed("curl --noproxy '*' --max-time 6 -sSf http://192.0.2.30:18080/exit-direct").strip() == "192.168.1.10"
            harness.sync_observations(10)
        finally:
            upstream.succeed("systemctl start proxy")
        harness.healthy()

        with subtest("Core daemon interruption blocks client and Exit Node WAN while keeping direct Tailnet alive"):
            client.succeed("systemctl stop sing-box")
            try:
                peer_ready()
                tailnet()
                harness.blocked()
            finally:
                client.succeed("systemctl --no-block start sing-box")
                client.succeed("systemctl --no-block restart site-network-connect sing-box")
            harness.healthy()

            client.succeed(
                "mkdir -p /run/systemd/system/mullvad-daemon.service.d; "
                "printf '[Service]\\nRestart=no\\n' > /run/systemd/system/mullvad-daemon.service.d/crash-test.conf; "
                "systemctl daemon-reload"
            )
            try:
                client.succeed("systemctl kill -s SIGKILL --kill-whom=main mullvad-daemon")
                client.succeed("ip link delete wg0-mullvad || test ! -e /sys/class/net/wg0-mullvad")
                peer_ready()
                tailnet()
                harness.blocked()
            finally:
                client.succeed("rm -f /run/systemd/system/mullvad-daemon.service.d/crash-test.conf; systemctl daemon-reload")
                client.succeed("systemctl restart mullvad-daemon site-network-connect")
            harness.healthy()

        # Explicit WireGuard (foo) and OpenVPN (bar) system interface endpoints coexist with ordinary routing.
        client_key = client.succeed("wg genkey").strip()
        server_key = upstream.succeed("wg genkey").strip()
        client_public = client.succeed("printf '%s' " + shlex.quote(client_key) + " | wg pubkey").strip()
        server_public = upstream.succeed("printf '%s' " + shlex.quote(server_key) + " | wg pubkey").strip()
        remote = json.loads(upstream.succeed("cat /run/proxy.json"))
        remote["endpoints"] = [
            {
                "type": "wireguard",
                "tag": "test-wg",
                "address": ["10.88.0.1/24"],
                "listen_port": 51830,
                "private_key": server_key,
                "peers": [{"public_key": client_public, "allowed_ips": ["10.88.0.2/32"]}],
            },
            {
                "type": "openvpn-server",
                "tag": "test-ovpn",
                "listen": "0.0.0.0",
                "listen_port": 1194,
                "address": ["10.89.0.1/24"],
                "users": [{"username": "synthetic", "password": "synthetic"}],
                "tls": {
                    "certificate_path": "${common.cert}",
                    "key_path": "${common.key}",
                    "verify_client_certificate": "none",
                },
            },
        ]
        upstream.succeed("printf '%s' " + shlex.quote(json.dumps(remote)) + " > /run/proxy.json; systemctl restart proxy")
        upstream.wait_until_succeeds("ss -Hlunp 'sport = :51830' | grep -F sing-box", timeout=30)
        provider["endpoints"] = [
            {
                "type": "wireguard",
                "tag": "private-wg",
                "system": True,
                "name": "foo",
                "address": ["10.88.0.2/32"],
                "private_key": client_key,
                "peers": [
                    {
                        "address": "192.168.1.20",
                        "port": 51830,
                        "public_key": server_public,
                        "allowed_ips": ["0.0.0.0/0"],
                    }
                ],
            },
            {
                "type": "openvpn-client",
                "tag": "private-ovpn",
                "system": True,
                "name": "bar",
                "server": "192.168.1.20",
                "server_port": 1194,
                "username": "synthetic",
                "password": "synthetic",
                "routes": ["0.0.0.0/0"],
                "tls": {
                    "server_name": "*.test.nix",
                    "certificate_path": "${common.tlsCA}",
                },
            },
        ]
        valid_provider_text = format_provider_text(provider)
        client.succeed("echo " + valid_provider_text + " > /run/provider.json; network-policy apply")
        for interface in ("foo", "bar"):
            client.wait_until_succeeds(
                "mullvad-exclude setpriv --reuid=desktop --regid=desktop --init-groups curl --noproxy '*' --interface "
                + interface
                + " --max-time 5 -fsS http://192.0.2.30:18080/interface | grep -Fx 192.168.1.20",
                timeout=60,
            )
        harness.healthy()

        # Activation failure during network-ipv6 off transition keeps the IPv6 packet guard intact.
        bad_provider = copy.deepcopy(provider)
        bad_provider["endpoints"][0]["name"] = "lo"
        client.succeed("echo " + shlex.quote(json.dumps(bad_provider)) + " > /run/provider.json")
        harness.set_ipv6("off", expect_failure=True)
        code, failed_status = client.execute("network-ipv6 status")
        assert code == 1, code
        state = json.loads(client.succeed("cat /run/site-network-policy/ipv6-state.json"))
        assert state["phase"] == "incomplete" and state["failed_step"] == "activating DNS and proxy configuration", state
        failure = json.loads(client.succeed("cat /run/site-network-policy/last-error.json"))
        assert failure["phase"] == "policy activation" and "sing-box.service" in failure["summary"], failure
        client.succeed("PYTHONPATH=${../../scripts/network} python3 -c 'import ipv6; assert ipv6.guard_status() == \"active\"'")
        checks.expect("Failed step: activating DNS and proxy configuration" in failed_status
                      and "sing-box.service" in failed_status and "IPv6 packet guard: active" in failed_status,
                      "status", "failed IPv6 transition")
        client.copy_from_machine("/run/site-network-policy/last-error.log", "ipv6-failure.log")
        harness.user(harness.blocked_http("desktop", "[2001:db8:2::30]", timeout=4))
        peer.succeed(harness.blocked_http("exit", "[2001:db8:2::30]", timeout=4))
        harness.sync_observations(10)

        client.succeed("echo " + valid_provider_text + " > /run/provider.json")
        harness.set_ipv6("off")
        ipv4_healthy(public4)
        harness.set_ipv6("on")
        harness.healthy()

        with subtest("Cold reboot without provider.json resets ipv6 to underlay while preserving Tailnet rescue and Lockdown"):
            harness.audit_ingress()
            harness.traffic_checkpoint("power-transition")
            runtime["release_guest"](client)
            harness.boot_client()
            client.wait_for_unit("multi-user.target")
            client.wait_for_unit("tailscaled.service")
            client.succeed("test ! -e /run/provider.json")
            harness.boot_underlay(checks)
            client.succeed(
                "test $(sysctl -n net.ipv6.conf.eth1.disable_ipv6) = 0",
                "test $(sysctl -n net.ipv6.conf.tailscale0.disable_ipv6) = 1",
            )
            harness.proxy_inactive()
            harness.ready_underlay()
            peer_ready()
            tailnet(ipv6=False)
            peer.succeed(f"curl --noproxy '*' --max-time 6 -fsS http://{client4}:18080/tailnet | grep -Fx {peer4}")
            harness.blocked(hold=True)

            harness.activate_provider(valid_provider_text)
            ipv4_healthy()
            harness.set_ipv6("on")
            harness.healthy()
            peer_ready()
            tailnet()

        harness.audit_final_observations()
  '';
}
