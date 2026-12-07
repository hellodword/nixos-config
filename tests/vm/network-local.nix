{ inputs }:
{ pkgs, lib, ... }:
let
  common = import ./network-common.nix {
    inherit inputs pkgs lib;
  };
  notification = import ../fixtures/notifications.nix { inherit pkgs; };
  caches = import ../../nix/cache-config.nix;
  oranc = inputs.self.packages.${pkgs.stdenv.hostPlatform.system}.oranc;
  cachePayload = pkgs.writeText "network-cache-payload" "shared host cache content\n";
  cacheURI = "http://${caches.local.listen}/cache.test.nix:5000/synthetic/network-cache";
  containerImage = pkgs.dockerTools.buildLayeredImage {
    name = "network-workflow";
    tag = "test";
    contents = [
      pkgs.busybox
      pkgs.curl
      pkgs.dig
      pkgs.netcat-openbsd
      pkgs.zstd
    ];
    extraCommands = ''
      mkdir -p www tmp
      printf 'container service\n' > www/index.html
    '';
    config.Cmd = [
      "sleep"
      "infinity"
    ];
  };
  compose = pkgs.writeText "network-compose.json" (
    builtins.toJSON {
      services = {
        app = {
          image = "network-workflow:test";
          init = true;
          restart = "unless-stopped";
        };
        web = {
          image = "network-workflow:test";
          init = true;
          command = [
            "httpd"
            "-f"
            "-p"
            "8080"
            "-h"
            "/www"
          ];
          restart = "unless-stopped";
          ports = [
            "18084:8080"
            "18085:8080"
          ];
        };
      };
      networks.default = {
        enable_ipv6 = true;
        ipam.config = [
          { subnet = "172.29.80.0/24"; }
          { subnet = "fd12:3456:789a::/64"; }
        ];
      };
    }
  );
in
{
  name = "network-local";
  globalTimeout = 1800;
  qemu.forceAccel = true;
  node.specialArgs = { inherit inputs; };
  defaults = common.mkDefaults {
    extraHosts = ''
      192.168.1.30 cache.test.nix
      192.0.2.30 nts.test.nix
    '';
    extraCertificateFiles = [ notification.ca ];
    extraPackages = [
      pkgs.gnupg
      pkgs.zstd
    ];
  };
  nodes = {
    client = {
      virtualisation.memorySize = lib.mkForce 3072;
      imports = [
        common.baseClient
        ../../profiles/laptop/persistence.nix
        ../../modules/services/containers.nix
        ../../modules/services/notifications.nix
        ../../modules/services/cache.nix
        notification.credentials
      ];
      site.containers.enable = true;
      site.network.ipv6.mode = "off";
      site.cache = caches.project // {
        enable = true;
      };
      networking.firewall.allowedTCPPorts = [ 18085 ];
      networking.firewall.interfaces.eth1.allowedUDPPorts = [ 18081 ];
      systemd.services.lan-discovery-probe = {
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        serviceConfig = {
          User = "desktop";
          ExecStart = "${common.python}/bin/python3 ${./network_common.py} --lan-probe 1716";
        };
      };
      virtualisation.emptyDiskImages = [ 2048 ];
      virtualisation.fileSystems."/persist" = {
        device = "/dev/vdb";
        fsType = "ext4";
        autoFormat = true;
        neededForBoot = true;
      };
      services.chrony.servers = lib.mkForce [ "nts.test.nix" ];
      systemd.services.chronyd.wantedBy = lib.mkOverride 40 [ "multi-user.target" ];
      virtualisation.docker.daemon.settings = {
        bip = "${caches.project.listenAddress}/16";
        ipv6 = true;
        fixed-cidr-v6 = "fd12:3456:789b::/64";
      };
    };
    upstream = {
      imports = [ common.baseUpstream ];
      networking.interfaces.eth1.ipv4.addresses = lib.mkForce [
        {
          address = "192.168.1.20";
          prefixLength = 24;
        }
      ];
    };
    target = {
      imports = [
        common.baseTarget
        notification.server
      ];
      services.openssh.enable = true;
      services.openssh.settings.PasswordAuthentication = false;
      services.chrony = {
        enable = true;
        enableNTS = true;
        servers = lib.mkForce [ ];
        extraConfig = ''
          local stratum 1
          allow 0.0.0.0/0
          ntsservercert ${common.cert}
          ntsserverkey ${common.key}
        '';
      };
      systemd.services.notification-fixture.serviceConfig.ExecStart =
        notification.command + " --address 198.51.100.30";
      nix.settings.experimental-features = [ "nix-command" ];
      virtualisation.additionalPaths = [ cachePayload ];
      services.dockerRegistry = {
        enable = true;
        listenAddress = "192.168.1.30";
        extraConfig.http.tls = {
          certificate = "${common.cert}";
          key = "${common.key}";
        };
      };
    };
  };
  testScript = ''
    import copy
    import json
    import runpy
    import shlex

    runtime = runpy.run_path("${inputs.infra.lib.testing.runtimePy}")
    helpers = runpy.run_path("${./network_common.py}")
    udp_probe_cmd = helpers["udp_probe_cmd"]
    fake_address = helpers["fake_address"]
    explicit_proxy = helpers["explicit_proxy"]
    make_provider = helpers["make_provider"]
    format_provider_text = helpers["format_provider_text"]

    with runtime["scenario"]([client, target, upstream], lambda: [
        (client, "network-state", "systemctl --failed --no-pager; ip rule; ip -6 rule; nft list ruleset; cat /run/continuous/*.json"),
        (client, "network-journal", "journalctl --namespace='*' -b -u sing-box -u site-network-underlay -u site-network-connect -u continuous -n 160 --no-pager"),
        (client, "udp-state", "ss -uanp; ${pkgs.conntrack-tools}/bin/conntrack -L -p udp --dst 192.0.2.30"),
        (target, "observations", "flock --shared /run/observations.jsonl tail -n 2000 /run/observations.jsonl"),
        (upstream, "proxy", "journalctl -b -u proxy -n 100 --no-pager"),
    ]):
        compose_command = "docker compose -p network-workflow -f ${compose}"
        compose_exec = compose_command + " exec -T --interactive=false app"

        def container_request(node, command):
            try:
                node.wait_until_succeeds("timeout -k 2 15 sh -c " + shlex.quote(command), timeout=60)
            except Exception as error:
                runtime["collect_failure"](error, [
                    (node, "container-services", "journalctl -u site-container-network -u systemd-resolved -n 80 --no-pager"),
                    (node, "container-routes", "ip -4 rule show; ip -6 rule show; ip -4 route show table all; ip -6 route show table all; ip -j address"),
                    (node, "container-firewall", "nft list ruleset"),
                    (node, "container-dns", "docker exec ordinary cat /etc/resolv.conf; docker network ls"),
                    (node, "container-ipv6", compose_exec + " ip -6 route; " + compose_exec + " ip -6 neigh"),
                ])
                raise

        def container_start(node):
            node.wait_for_unit("site-container-network.service")
            node.succeed("docker load -i ${containerImage}", timeout=120)
            node.succeed("docker run -d --init --restart unless-stopped --name ordinary network-workflow:test")
            node.succeed(compose_command + " up -d", timeout=60)

        def container_web(node, proxy_source, ipv6=False, lockdown_client=False):
            names = ("web.direct.test", "web.proxy.test") if lockdown_client else ("www.example.cn", "www.example.org")
            sources = ("192.168.1.10" if lockdown_client else proxy_source, proxy_source)
            checks = [
                command + " sh -c " + shlex.quote(
                    f'observed=$(curl -4 --noproxy "*" --max-time 6 -sSf http://{name}:18080/container) && test "$observed" = {source}'
                )
                for command in ("docker exec ordinary", compose_exec)
                for name, source in zip(names, sources)
            ]
            if ipv6:
                checks.append(
                    compose_exec + " sh -c " + shlex.quote(
                        'observed=$(curl -6 --noproxy "*" --max-time 6 -sSf "http://[2001:db8:2::30]:18080/container") && test "$observed" = 2001:db8:10::20'
                    )
                )
            container_request(
                node,
                'pids=""; '
                + " ".join(f'({check}) & pids="$pids $!";' for check in checks)
                + ' rc=0; for pid in $pids; do wait "$pid" || rc=1; done; exit "$rc"',
            )

        def container_blocked_checks():
            client.wait_until_succeeds(
                "test \"$(docker inspect -f '{{.State.Running}}' ordinary 2>/dev/null)\" = true && "
                f"app_id=$({compose_command} ps -q app) && test -n \"$app_id\" && "
                "test \"$(docker inspect -f '{{.State.Running}}' \"$app_id\" 2>/dev/null)\" = true",
                timeout=60,
            )
            return [
                f"! {command} curl --max-time 4 -sSf http://198.51.100.30:18080/container-blocked"
                for command in ("docker exec ordinary", compose_exec)
            ]

        harness = helpers["NetworkHarness"](
            client=client,
            target=target,
            upstream=upstream,
            runtime=runtime,
            ca_cert="${common.tlsCA}",
            container_healthy=lambda: container_web(client, "192.168.1.20", ipv6=True, lockdown_client=True),
            container_blocked=container_blocked_checks,
            command_runner=container_request,
        )

        def container_local(node, address="192.168.1.10", lockdown_client=False):
            container_request(node, compose_exec + " curl --max-time 6 -fsS http://web:8080 | grep -Fx 'container service'")
            for host in ("127.0.0.1", address):
                container_request(node, "curl --max-time 6 -fsS http://" + host + ":18084 | grep -Fx 'container service'")
            gateway = node.succeed("docker inspect ordinary --format '{{.NetworkSettings.Networks.bridge.Gateway}}'").strip()
            source = node.succeed("docker inspect ordinary --format '{{.NetworkSettings.Networks.bridge.IPAddress}}'").strip()
            container_request(node, f"docker exec ordinary curl --max-time 6 -fsS http://{gateway}:18080/host | grep -Fx {source}")
            container_request(
                node,
                udp_probe_cmd(gateway, 18081, source, netns_pid_cmd="docker inspect -f '{{.State.Pid}}' ordinary"),
            )
            custom = node.succeed(compose_command + " ps -q app").strip()
            network = json.loads(node.succeed("docker inspect " + custom))[0]["NetworkSettings"]["Networks"]
            custom_network = next(iter(network.values()))
            for command, endpoint, expected in (
                (compose_exec, custom_network["Gateway"], custom_network["IPAddress"]),
                ("docker exec ordinary", address, source),
            ):
                container_request(node, f"{command} curl --max-time 6 -fsS http://{endpoint}:18080/host | grep -Fx {expected}")
            container_request(
                node,
                udp_probe_cmd(
                    custom_network["Gateway"],
                    18081,
                    custom_network["IPAddress"],
                    netns_pid_cmd="docker inspect -f '{{.State.Pid}}' " + shlex.quote(custom),
                ),
            )
            name = "web.proxy.test" if lockdown_client else "www.example.org"
            harness.intercepted_dns(node, name, ["", "docker exec ordinary ", compose_exec + " "], use_fake_ip=lockdown_client)

        def shared_cache(node, cache_nar_hash):
            node.wait_for_unit("oranc.service")
            narinfo = node.succeed("curl --max-time 15 -fsS ${cacheURI}/${
              builtins.substring 0 32 (builtins.baseNameOf cachePayload)
            }.narinfo")
            fields = dict(line.split(": ", 1) for line in narinfo.splitlines() if ": " in line)
            assert fields["StorePath"] == "${cachePayload}" and fields["Sig"].startswith("network-cache-test:"), fields
            nar_url = "${cacheURI}/" + fields["URL"]
            for prefix in ("", "docker exec ordinary ", compose_exec + " "):
                command = "set -eu; curl --max-time 15 -fsS " + shlex.quote(nar_url) + " -o /tmp/cache-payload.nar.zst; "
                command += "zstd -dc /tmp/cache-payload.nar.zst | sha256sum | cut -d' ' -f1 | grep -Fx " + cache_nar_hash
                container_request(node, prefix + "sh -c " + shlex.quote(command))

            node.wait_for_unit("harmonia.socket")
            node.wait_for_unit("harmonia.service")
            cache_info = node.succeed("curl --max-time 5 -fsS ${caches.hostStore.uri}/nix-cache-info")
            info_fields = dict(line.split(": ", 1) for line in cache_info.splitlines() if ": " in line)
            assert info_fields.get("StoreDir") == "/nix/store" and info_fields.get("Priority") == "${toString caches.hostStore.priority}", info_fields
            system_path = node.succeed("readlink -f /run/current-system").strip()
            system_hash = system_path.removeprefix("/nix/store/")[:32]
            store_narinfo = node.succeed(f"curl --max-time 10 -fsS ${caches.hostStore.uri}/{system_hash}.narinfo")
            store_fields = dict(line.split(": ", 1) for line in store_narinfo.splitlines() if ": " in line)
            assert store_fields["StorePath"] == system_path, store_fields
            store_nar_url = "${caches.hostStore.uri}/" + store_fields["URL"]
            for prefix in ("", "docker exec ordinary ", compose_exec + " "):
                command = "set -eu; curl --max-time 15 -fsS -H 'Accept-Encoding: zstd' " + shlex.quote(store_nar_url) + " -o /tmp/host-store.nar.zst; "
                command += "test -s /tmp/host-store.nar.zst"
                container_request(node, prefix + "sh -c " + shlex.quote(command))

            target.succeed("ip route replace ${caches.hostStore.listenAddress}/32 via 192.168.1.10 dev eth1")
            try:
                target.fail("curl --max-time 2 -fsS ${caches.hostStore.uri}/nix-cache-info")
            finally:
                target.execute("ip route del ${caches.hostStore.listenAddress}/32 via 192.168.1.10 dev eth1")
            node.succeed("systemctl start site-devcontainer-cache-prune.service", timeout=60)

        def local_access():
            target.succeed("curl --noproxy '*' --max-time 6 -fsS http://192.168.1.10:18080/lan | grep -Fx 192.168.1.30")
            target.succeed(udp_probe_cmd("192.168.1.10", 18081, "192.168.1.30", payload="lan"))
            target.succeed(udp_probe_cmd("192.168.1.10", 18081, "192.0.2.30", payload="public", source_ip="192.0.2.30"))
            target.succeed("curl --noproxy '*' --max-time 6 -fsS http://192.168.1.10:18084 | grep -Fx 'container service'")
            target.succeed("curl --interface 192.0.2.30 --noproxy '*' --max-time 6 -fsS http://192.168.1.10:18085 | grep -Fx 'container service'")
            for port in (18080, 18084):
                target.fail(f"curl --interface 192.0.2.30 --noproxy '*' --max-time 2 -fsS http://192.168.1.10:{port}/public")
            target.fail("curl --interface 192.0.2.30 --proxy socks5h://192.168.1.10:10800 --max-time 2 -fsS http://web.proxy.test:18080/public")

            # Lightweight TCP/UDP firewall & broadcast probe on KDE Connect's 1714-1764 range.
            target.succeed("curl --noproxy '*' --max-time 6 -fsS http://192.168.1.10:1716/kdeconnect | grep -Fx 192.168.1.30")
            target.succeed(udp_probe_cmd("192.168.1.10", 1716, "192.168.1.30", payload="kdeconnect-unicast"))
            target.succeed(
                udp_probe_cmd(
                    "192.168.1.255",
                    1716,
                    "192.168.1.30",
                    payload="kdeconnect-broadcast",
                    source_ip="192.168.1.30",
                    broadcast=True,
                )
            )
            harness.user(
                "python3 -c 'import socket; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); "
                "s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1); "
                "assert s.sendto(b\"kdeconnect-discover\", (\"255.255.255.255\", 1716)) == 19'"
            )
            target.fail("curl --interface 192.0.2.30 --noproxy '*' --max-time 2 -fsS http://192.168.1.10:1716/public")
            target.fail(udp_probe_cmd("192.168.1.10", 1716, "192.0.2.30", payload="kdeconnect-public", source_ip="192.0.2.30"))

        def local_ipv4_healthy():
            client.wait_until_succeeds("network-ipv6 status", timeout=60)
            harness.ipv4_only_node_healthy(client)
            if harness.containers_active:
                container_web(client, "192.168.1.20", ipv6=False, lockdown_client=True)
                client.fail(compose_exec + " curl -6 --noproxy '*' --max-time 4 -fsS 'http://[2001:db8:2::30]:18080/container'")
            harness.traffic_checkpoint("ipv4")

        target.start()
        upstream.start()
        target.wait_for_unit("observer.service")
        target.wait_for_open_port(18082, addr="2001:db8:2::30")
        upstream.wait_for_unit("proxy.service")
        upstream.wait_for_open_port(24001)
        target.wait_for_unit("docker-registry.service")
        target.wait_for_unit("notification-fixture.service")

        target.succeed("umask 077; nix key generate-secret --key-name network-cache-test > /run/cache-signing-key")
        publisher = (
            'ORANC_SIGNING_KEY="$(cat /run/cache-signing-key)" '
            "${oranc}/bin/oranc push --registry cache.test.nix:5000 --repository synthetic/network-cache "
            "--no-closure --parallel 1 --zstd-level 3"
        )
        target.succeed(publisher + " initialize --priority 41")
        target.succeed(publisher + " <<'PATHS'\n${cachePayload}\nPATHS")
        cache_nar_hash = target.succeed("nix hash path --type sha256 --base16 ${cachePayload}").strip()

        client.start()
        client.wait_for_unit("site-network-routing.service")
        client.wait_for_unit("lan-discovery-probe.service")
        client.wait_for_open_port(1716)
        harness.verify_base_security()
        harness.ready_underlay()

        with subtest("cold boot waits for credentials and ignores an addressless physical default"):
            client.wait_for_unit("multi-user.target")
            client.succeed("test ! -e /run/provider.json")
            harness.proxy_inactive()
            harness.blocked()
            client.succeed("ip link set eth2 up", "ip -4 route add default dev eth2 metric 1")
            try:
                client.succeed("test -e /sys/class/net/eth2/device && test -z \"$(ip -4 -o addr show dev eth2 scope global)\"")
                probe = "import sys; sys.path.insert(0, '${../../scripts/network}'); import underlay; assert underlay.observe()['interface'] == 'eth1'"
                client.succeed("python3 -c " + shlex.quote(probe))
            finally:
                client.succeed("ip -4 route del default dev eth2 metric 1")

        provider = make_provider("${common.tlsCA}")
        provider_text = harness.apply_initial_provider(provider)
        harness.healthy()

        client.wait_until_succeeds(
            "systemctl is-active chronyd.service && chronyc -n sources | grep -F '192.0.2.30'",
            timeout=60,
        )
        harness.user("dig @127.0.0.1 -p 5300 +short cache.nixos.org A | grep -Fx 198.51.100.30")
        client.wait_until_succeeds(
            "journalctl --namespace=network -u site-dns-events -o cat --no-pager | "
            "network-dns-log --name cache.nixos.org | grep '40-purpose-'"
        )

        container_start(client)
        runpy.run_path("${./network_exclude.py}")["run"](client, target)
        harness.containers_active = True
        container_web(client, "192.168.1.20", ipv6=True, lockdown_client=True)
        container_local(client, lockdown_client=True)
        shared_cache(client, cache_nar_hash)
        local_access()

        explicit_proxy(client, "127.0.0.1")
        explicit_proxy(target, "192.168.1.10")
        container_request(
            client,
            "docker exec ordinary curl --proxy socks5h://172.17.0.1:10800 --max-time 8 -fsS "
            "http://web.proxy.test:18080/explicit | grep -Fx 192.168.1.20",
        )
        client.succeed('ssh-keygen -q -t ed25519 -N "" -f /run/proxy-test-key')
        public_key = client.succeed("cat /run/proxy-test-key.pub")
        target.succeed("install -d -m700 /root/.ssh; printf %s " + shlex.quote(public_key) + " > /root/.ssh/authorized_keys")
        client.succeed(
            "ssh -n -i /run/proxy-test-key -o UserKnownHostsFile=/run/proxy-known-hosts "
            "-o StrictHostKeyChecking=accept-new -o 'ProxyCommand=nc -x 127.0.0.1:10800 %h %p' "
            "root@198.51.100.30 printf proxy-ssh | grep -Fx proxy-ssh"
        )
        harness.intercepted_dns(client, "web.proxy.test", ["", compose_exec + " "], dual=True, use_fake_ip=True)
        assert client.succeed(
            "curl -6 --noproxy '*' --cacert ${common.tlsCA} --max-time 10 -fsS https://proxy.test.nix:18087/dual"
        ).strip() in {"192.168.1.20", "2001:db8:10::20"}

        client.wait_for_unit("docker-site-apprise.service")
        client.wait_for_unit("docker-site-bark.service")
        client.succeed("systemctl stop site-notification-network.service")
        notification_network = client.succeed("docker network inspect -f '{{.Id}}' site-notifications")
        client.succeed("docker network create disposable-workflow; systemctl start docker-prune.service", timeout=120)
        client.fail("docker network inspect disposable-workflow")
        assert client.succeed("docker network inspect -f '{{.Id}}' site-notifications") == notification_network
        client.succeed("systemctl start site-notification-network.service", timeout=120)
        client.wait_until_succeeds("su -s /bin/sh sender -c 'bark 分流出口通知'", timeout=180)
        notification_events = [
            json.loads(line)
            for line in target.succeed("cat /run/notification-fixture/events.jsonl").splitlines()
        ]
        delivered = [
            event
            for event in notification_events
            if event["status"] == 200
            and event["body"].get("aps", {}).get("alert", {}).get("body") == "分流出口通知"
        ]
        assert delivered and all(event["peer"] == "192.168.1.20" for event in delivered), delivered

        with subtest("Docker bridges follow network-ipv6 mode transitions"):
            harness.traffic_checkpoint("transition")
            client.succeed(
                "network-ipv6 off",
                "test $(sysctl -n net.ipv6.conf.eth1.disable_ipv6) = 1",
                "test $(sysctl -n net.ipv6.conf.docker0.disable_ipv6) = 1",
            )
            local_ipv4_healthy()
            harness.traffic_checkpoint("transition")
            client.succeed("network-ipv6 on")
            harness.healthy()

        harness.traffic_checkpoint("transition")
        client.succeed("systemctl restart docker")
        harness.healthy()
        container_local(client, lockdown_client=True)
        local_access()
        client.succeed(compose_command + " down; " + compose_command + " up -d", timeout=60)
        container_local(client, lockdown_client=True)
        container_web(client, "192.168.1.20", ipv6=True, lockdown_client=True)

        with subtest("live policy hot-update, invalid rejection, and atomic activation rollback"):
            client.succeed("network-policy check")
            generation = client.succeed("readlink /run/site-network-policy/current")
            client.succeed(
                "install -d -m700 /var/lib/network-policy/route.d; "
                "printf '%s' '{\"rules\":[{\"rule_set\":\"missing\",\"outbound\":\"direct\"}]}' > /var/lib/network-policy/route.d/05-local.json"
            )
            client.fail("network-policy apply")
            assert generation == client.succeed("readlink /run/site-network-policy/current")

            override = {"rules": [{"domain": ["live.policy.example"], "outbound": "direct"}]}
            client.succeed(
                "printf '%s' " + shlex.quote(json.dumps(override)) + " > /var/lib/network-policy/route.d/05-local.json; "
                "network-policy apply"
            )
            harness.healthy()
            harness.user("dig @127.0.0.1 -p 5300 +short live.policy.example A | grep -Fx 192.0.2.30")
            assert harness.http("live.policy.example") in {"192.168.1.10", "2001:db8:10::10"}

            dns_pids = client.succeed("systemctl show site-dns site-dns-race-cn site-dns-race-global -p MainPID")
            provider["outbounds"][0]["tag"] = "second-node"
            provider_text = format_provider_text(provider)
            connection = (
                "// independent TCP routing\n"
                '{"rules":[{"domain":"live.policy.example","port":18080,"network":"tcp","outbound":"second-node"},],}'
            )
            client.succeed(
                "install -d -m700 /var/lib/network-policy/connection.d; "
                "printf '%s' " + shlex.quote(connection) + " > /var/lib/network-policy/connection.d/03-work.jsonc; "
                "echo " + provider_text + " > /run/provider.json; "
                "network-policy apply"
            )
            harness.healthy()
            harness.user("dig @127.0.0.1 -p 5300 +short live.policy.example A | grep -Fx 192.0.2.30")
            assert harness.http("live.policy.example") in {"192.168.1.20", "2001:db8:10::20"}
            assert client.succeed("systemctl show site-dns site-dns-race-cn site-dns-race-global -p MainPID") == dns_pids

            client.succeed(
                "rm -f /var/lib/network-policy/route.d/05-local.json /var/lib/network-policy/connection.d/03-work.jsonc; "
                "network-policy apply"
            )
            dns_pids = client.succeed("systemctl show site-dns site-dns-race-cn site-dns-race-global -p MainPID")
            harness.healthy()

            harness.user("dig blocked.test | grep NXDOMAIN")
            harness.http("blocked.test", True)
            for hostname, sources in (
                ("web.direct.test", {"192.168.1.10", "2001:db8:10::10"}),
                ("web.proxy.test", {"192.168.1.20", "2001:db8:10::20"}),
            ):
                observed = harness.http(hostname)
                assert observed in sources, (hostname, observed, sources)
            persistent_fake4 = fake_address(client, "web.direct.test")
            persistent_fake6 = fake_address(client, "web.direct.test", "AAAA")

            client.succeed("echo '{\"outbounds\":[]}' > /run/provider.json")
            client.fail("network-policy apply")
            client.succeed("echo " + provider_text + " > /run/provider.json")

            client.succeed("systemctl stop site-network-underlay")
            for state, restart in (("failed", "no"), ("activating", "on-failure")):
                dropin = "[Service]\nExecStartPre=/run/current-system/sw/bin/false\nRestart=" + restart + "\nRestartSec=1h\n"
                client.succeed(
                    "mkdir -p /run/systemd/system/sing-box.service.d; printf %s "
                    + shlex.quote(dropin)
                    + " > /run/systemd/system/sing-box.service.d/recovery-fixture.conf; systemctl daemon-reload"
                )
                client.fail("systemctl restart sing-box")
                client.wait_until_succeeds("test $(systemctl show sing-box -p ActiveState --value) = " + state)
                client.succeed("rm /run/systemd/system/sing-box.service.d/recovery-fixture.conf; systemctl daemon-reload; network-policy apply")
                assert dns_pids == client.succeed("systemctl show site-dns site-dns-race-cn site-dns-race-global -p MainPID")
                harness.healthy()
            client.succeed("systemctl start site-network-underlay")

            generation = client.succeed("readlink /run/site-network-policy/current")
            credential = client.succeed("sha256sum /run/site-network-policy/current/provider.json")
            wg_key = client.succeed("wg genkey").strip()
            wg_pub = client.succeed("printf '%s' " + shlex.quote(wg_key) + " | wg pubkey").strip()
            bad_provider = copy.deepcopy(provider)
            bad_provider["outbounds"][0]["tag"] = "rollback-candidate"
            bad_provider["endpoints"] = [
                {
                    "type": "wireguard",
                    "tag": "bad-wg",
                    "system": True,
                    "name": "lo",
                    "address": ["10.88.0.2/32"],
                    "private_key": wg_key,
                    "peers": [{"address": "192.168.1.20", "port": 51830, "public_key": wg_pub, "allowed_ips": ["0.0.0.0/0"]}],
                }
            ]
            client.succeed("echo " + shlex.quote(json.dumps(bad_provider)) + " > /run/provider.json")
            client.succeed("network-policy check")
            activation_failure = client.fail("network-policy apply 2>&1")
            assert "sing-box.service" in activation_failure, activation_failure
            diagnostic = json.loads(client.succeed("cat /run/site-network-policy/last-error.json"))
            assert diagnostic["phase"] == "policy activation" and "sing-box.service" in diagnostic["summary"], diagnostic
            assert generation == client.succeed("readlink /run/site-network-policy/current")
            assert credential == client.succeed("sha256sum /run/site-network-policy/current/provider.json")
            assert dns_pids == client.succeed("systemctl show site-dns site-dns-race-cn site-dns-race-global -p MainPID")
            client.succeed("echo " + provider_text + " > /run/provider.json")
            harness.healthy()

        # Journal namespace isolation and fast Mullvad log rotation.
        client.succeed("printf '%s\\n' backup-history-fixture | systemd-cat -t backup-history-fixture")
        harness.user("dig @127.0.0.1 -p 5300 +short direct.test A | grep -Fx 192.0.2.30")
        client.wait_until_succeeds(
            "journalctl --namespace=network -u site-dns-events -o cat --no-pager | "
            "network-dns-log --name direct.test | grep '40-fixture.json/rules/2'"
        )
        client.wait_until_succeeds("journalctl --namespace=network -u site-dns-race-cn -o cat --no-pager | grep direct.test")
        client.succeed(
            "python3 -c 'import dns.message,dns.query; from pathlib import Path; "
            "r=dns.query.tcp(dns.message.make_query(\"large.direct.test\",\"TXT\"),\"127.0.0.1\",port=5300); "
            "assert r.answer[0][0].strings==(b\"x\"*200,)*200; "
            "Path(\"/run/large-answer.wire\").write_bytes(r.to_wire(max_size=65535))'"
        )
        client.wait_until_succeeds(
            "journalctl --namespace=network -u site-dns-events -o cat --no-pager | "
            "network-dns-log --name large.direct.test > /run/large-events.jsonl; "
            "python3 -c 'import json,dns.message; from pathlib import Path; "
            "expected=dns.message.from_wire(Path(\"/run/large-answer.wire\").read_bytes()).answer; "
            "events=[json.loads(line) for line in Path(\"/run/large-events.jsonl\").read_text().splitlines()]; "
            "assert any(e[\"identity\"]==\"dnsdist-client\" and dns.message.from_text(e[\"dns\"]).answer==expected for e in events)'"
        )
        client.succeed("journalctl --namespace=network -u sing-box -o cat --no-pager | grep DEBUG")
        client.succeed("journalctl -u mullvad-daemon -o cat --no-pager | grep DEBUG")
        pids = client.succeed("systemctl show mullvad-daemon sing-box site-dns -p MainPID")
        client.succeed(
            "install -d -m 0755 /var/lib/logrotate && "
            "install -m 0600 /dev/null /var/lib/logrotate/site-network.status && "
            "printf 'logrotate state -- version 2\\n\"/var/log/mullvad-vpn/daemon.log\" 2020-1-1-0:0:0\\n' > /var/lib/logrotate/site-network.status && "
            "python3 -c 'from pathlib import Path; p=Path(\"/var/log/mullvad-vpn/daemon.log\"); "
            "p.open(\"a\").write(\"[2026-01-01 00:00:00.000][mullvad_daemon][INFO] rotation-fixture\\n\" * 256)'"
        )
        client.succeed("systemctl start site-network-logrotate; gzip -t /var/log/mullvad-vpn/daemon.log.1.gz")
        harness.healthy()
        assert pids == client.succeed("systemctl show mullvad-daemon sing-box site-dns -p MainPID")
        client.succeed("journalctl --namespace=network --sync; journalctl --namespace=network --rotate")
        client.succeed("journalctl -t backup-history-fixture -o cat --no-pager | grep -Fx backup-history-fixture")
        client.succeed("test -z \"$(journalctl _SYSTEMD_UNIT=site-dns-events.service -o cat --no-pager)\"")
        harness.user("dig @127.0.0.1 -p 5300 +short after-rotation.direct.test A | grep -Fx 192.0.2.30")
        client.wait_until_succeeds(
            "journalctl --namespace=network -u site-dns-events -o cat --no-pager | "
            "network-dns-log --name after-rotation.direct.test | grep 192.0.2.30"
        )
        upstream.fail("nc -z -w2 192.168.1.10 5300")

        # Single unbound UDP socket policy switch, ICMP lockdown, and nftables reload.
        code = "import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(4); "
        code += "s.sendto(b'direct-udp',('192.0.2.30',18081)); assert s.recv(100)==b'192.168.1.10'; "
        code += "s.sendto(b'proxy-udp',('198.51.100.30',18081)); assert s.recv(100)==b'192.168.1.20'"
        harness.user("python3 -c " + shlex.quote(code))
        harness.user("ping -c1 -W2 198.51.100.30", True)
        harness.user("ping -6 -c1 -W2 2001:db8:2::30", True)
        client.succeed("systemctl reload nftables")
        harness.healthy()

        for unit in ("sing-box", "site-network-routing", "mullvad-daemon"):
            client.succeed("systemctl stop " + unit)
            local_access()
            harness.blocked()
            if unit == "site-network-routing":
                for family, source, destination in (
                    ("AF_INET", "192.168.1.10", "192.0.2.30"),
                    ("AF_INET6", "2001:db8:10::10", "2001:db8:1::30"),
                ):
                    code = f"import socket; s=socket.socket(socket.{family}, socket.SOCK_DGRAM); s.settimeout(3); "
                    code += f"s.bind(({source!r},19081)); s.sendto(b'excluded-port-reuse',({destination!r},18081)); "
                    code += f"assert s.recv(100).decode()=={source!r}"
                    command = "python3 -c " + shlex.quote(code)
                    client.succeed("mullvad-exclude setpriv --reuid=desktop --regid=desktop --init-groups " + command)
                    harness.user(command, True)
            client.succeed("systemctl --no-block start " + unit)
            client.succeed("systemctl --no-block restart site-network-connect sing-box")
            harness.healthy()

        with subtest("manual disconnect survives physical link changes"):
            client.succeed("network-lockdown disconnect")
            harness.proxy_inactive()
            harness.blocked()
            client.succeed("nmcli connection down underlay")
            harness.offline_underlay()
            harness.proxy_inactive()
            client.succeed("nmcli connection up underlay")
            harness.ready_underlay()
            client.succeed("network-policy reconcile-runtime")
            harness.proxy_inactive()
            assert "Disconnected" in client.succeed("network-lockdown status")
            harness.blocked()
            client.succeed("network-lockdown connect")
            harness.healthy()

        with subtest("abrupt mullvad-daemon loss preserves lockdown"):
            client.succeed(
                "mkdir -p /run/systemd/system/mullvad-daemon.service.d; "
                "printf '[Service]\\nRestart=no\\n' > /run/systemd/system/mullvad-daemon.service.d/crash-test.conf; "
                "systemctl daemon-reload"
            )
            try:
                client.succeed("systemctl kill -s SIGKILL --kill-whom=main mullvad-daemon")
                status, observed = client.execute(
                    "su -s /bin/sh desktop -c "
                    + shlex.quote("curl --noproxy '*' --max-time 6 -sSf http://198.51.100.30:18080/daemon-loss")
                )
                assert status != 0 or observed == "192.168.1.20"
                client.succeed("ip link delete wg0-mullvad || test ! -e /sys/class/net/wg0-mullvad")
                harness.blocked()
            finally:
                client.succeed("rm -f /run/systemd/system/mullvad-daemon.service.d/crash-test.conf; systemctl daemon-reload")
                client.succeed("systemctl restart mullvad-daemon site-network-connect")
        harness.healthy()

        harness.traffic_checkpoint("transition")
        client.succeed("nmcli connection down underlay")
        harness.blocked()
        harness.offline_underlay()
        harness.proxy_inactive()
        harness.traffic_checkpoint("transition")
        client.succeed("nmcli connection up underlay")
        harness.ready_underlay()
        harness.healthy()

        persistent = {"rules": [{"domain": "persisted.policy.example", "outbound": "direct"}]}
        client.succeed(
            "printf '%s' " + shlex.quote(json.dumps(persistent)) + " > /var/lib/network-policy/route.d/05-local.json; "
            "network-policy apply"
        )
        client.succeed("journalctl --namespace=network --sync; journalctl --sync")

        for preserve_fakeip in (True, False):
            harness.traffic_checkpoint("transition")
            client.succeed("network-ipv6 on")
            harness.healthy()
            harness.opaque_egress(persistent_fake4, {"192.168.1.10", "2001:db8:10::10"})
            harness.opaque_egress(persistent_fake6, {"192.168.1.10", "2001:db8:10::10"})
            harness.traffic_checkpoint("power-transition")
            runtime["release_guest"](client, crash=not preserve_fakeip)
            client.start()
            client.wait_for_unit("multi-user.target")
            client.wait_for_unit("lan-discovery-probe.service")
            client.wait_for_open_port(1716)
            client.wait_for_unit("site-network-exclude-dns.service")
            assert harness.user("network-exclude dig +time=3 +tries=1 +short web.proxy.test A").strip() == "198.51.100.30"
            client.succeed(
                "journalctl --namespace=network -u site-dns-events -o cat --no-pager | "
                "network-dns-log --name after-rotation.direct.test | grep 192.0.2.30"
            )
            client.succeed("journalctl -t backup-history-fixture -o cat --no-pager | grep -Fx backup-history-fixture")
            client.succeed("test -s /var/log/mullvad-vpn/daemon.log.1.gz")
            harness.proxy_inactive()
            harness.blocked()
            harness.ready_underlay()
            client.succeed("install -m600 /dev/null /run/provider.json; echo " + provider_text + " > /run/provider.json; network-policy apply")
            local_ipv4_healthy()
            harness.traffic_checkpoint("transition")
            client.succeed("network-ipv6 on")
            harness.healthy()
            client.succeed("network-ipv6 status")
            container_local(client, lockdown_client=True)
            if preserve_fakeip:
                harness.opaque_egress(persistent_fake4, {"192.168.1.10", "2001:db8:10::10"})
                harness.opaque_egress(persistent_fake6, {"192.168.1.10", "2001:db8:10::10"})
                assert fake_address(client, "web.direct.test") == persistent_fake4
                assert fake_address(client, "web.direct.test", "AAAA") == persistent_fake6
            else:
                for kind in ("A", "AAAA"):
                    harness.opaque_egress(fake_address(client, "web.direct.test", kind), {"192.168.1.10", "2001:db8:10::10"})
            harness.user("dig @127.0.0.1 -p 5300 +short persisted.policy.example A | grep -Fx 192.0.2.30")
            assert harness.http("persisted.policy.example") in {"192.168.1.10", "2001:db8:10::10"}

        harness.audit_final_observations(expected_flow_count=8)
  '';
}
