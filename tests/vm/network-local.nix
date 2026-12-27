{ inputs }:
{ pkgs, lib, ... }:
let
  common = import ./network-common.nix {
    inherit inputs pkgs lib;
  };
  notification = import ../fixtures/notifications.nix { inherit pkgs; };
  notificationPackages = import ../../nix/notifications.nix {
    inherit pkgs;
    caBundle = notification.ca;
  };
  caches = import ../../nix/cache-config.nix;
  oranc = inputs.self.packages.${pkgs.stdenv.hostPlatform.system}.oranc;
  cachePayload = pkgs.writeText "network-cache-payload" "shared host cache content\n";
  cacheNarinfo = "${builtins.substring 0 32 (builtins.baseNameOf cachePayload)}.narinfo";
  cacheURI = "http://${caches.local.listen}/cache.test.nix:5000/synthetic/network-cache";
  upstreamPublicKey = "network-cache-test:WjE+d1T8CEiWTNjboZjvcErwIc2ZvaxxGJIg2xlQZMY=";
  uploadPublicKey = "devcontainer-local-1:R5qKwREJQgkNP38RhFlfDYev7KYt/Aak+pGyyGolQwQ=";
  # Assemble Nix's 64-byte Ed25519 fixture keys only inside the guests.
  cacheKey = pkgs.writeText "network-cache-key.py" ''
    from base64 import b64decode, b64encode
    from hashlib import sha256
    import sys

    name, public = sys.argv[1].split(":")
    seed = sha256(sys.argv[2].encode()).digest()
    print(name + ":" + b64encode(seed + b64decode(public)).decode())
  '';
  pruneImage = pkgs.dockerTools.buildLayeredImage {
    name = "cache-prune";
    tag = "test";
    contents = [
      pkgs.busybox
      (pkgs.writeScriptBin "devcontainer-runtime" ''
        #!/bin/sh
        set -eu
        test "$*" = "prune-caches --idle"
        test "$(ls /sys/class/net)" = lo
        cd /var/cache/fixture
        grep -Fx expired stale
        rm stale
      '')
    ];
    extraCommands = "mkdir -p usr/bin && ln -s /bin/devcontainer-runtime usr/bin/devcontainer-runtime";
    config.User = "1000:100";
    config.Labels."devcontainers.nix.cache-layout" = builtins.toJSON {
      version = 1;
      mounts = [
        {
          id = "fixture";
          target = "/var/cache/fixture";
          mode = "0700";
        }
      ];
    };
  };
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
      pkgs.netcat-openbsd
      pkgs.zstd
    ];
  };
  nodes = {
    client = {
      virtualisation.memorySize = lib.mkForce 3072;
      virtualisation.emptyDiskImages = [ 2048 ];
      imports = [
        common.baseClient
        ../../modules/services/containers.nix
        ../../modules/services/notifications.nix
        ../../modules/services/cache.nix
        notification.credentials
      ];
      site.containers.enable = true;
      site.containers.sharedCache = {
        publicKey = uploadPublicKey;
        upstream = {
          urls = [ cacheURI ];
          publicKeys = [ upstreamPublicKey ];
        };
      };
      site.containers.sharedCachePrune.image = "${pruneImage.imageName}:${pruneImage.imageTag}";
      site.network = {
        dns.fakeIP.excludeFile = "/var/lib/network-policy/fakeip-exclude.jsonc";
        runtimeRouteDirectory = "/var/lib/network-policy/route.d";
        runtimeConnectionDirectory = "/var/lib/network-policy/connection.d";
      };
      systemd.tmpfiles.rules = [
        "d /var/lib/network-policy 0700 root root -"
        "f /var/lib/network-policy/fakeip-exclude.jsonc 0600 root root - {}"
      ];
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
      services.chrony.servers = lib.mkForce [ "nts.test.nix" ];
      systemd.services.chronyd.wantedBy = lib.mkOverride 40 [ "multi-user.target" ];
      virtualisation.docker.daemon.settings = {
        bip = "${caches.bridgeAddress}/16";
        ipv6 = true;
        fixed-cidr-v6 = "fd12:3456:789b::/64";
      };
    };
    upstream = {
      imports = [ common.baseUpstream ];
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
      systemd.services.lan-discovery-recorder = {
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        serviceConfig.ExecStart = "${common.python}/bin/python3 ${./network_common.py} --lan-probe 1716 --record-only /run/target-kdeconnect.jsonl";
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
    import time

    runtime = runpy.run_path("${inputs.infra.lib.testing.runtimePy}")
    helpers = runpy.run_path("${./network_common.py}")
    udp_probe_cmd = helpers["udp_probe_cmd"]
    fake_address = helpers["fake_address"]
    explicit_proxy = helpers["explicit_proxy"]
    make_provider = helpers["make_provider"]
    format_provider_text = helpers["format_provider_text"]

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

    def container_start():
        client.wait_for_unit("site-container-network.service")
        client.succeed("docker load -i ${containerImage}", timeout=120)
        client.succeed("docker load -i ${pruneImage}", timeout=60)
        client.succeed("docker run -d --init --restart unless-stopped --name ordinary network-workflow:test")
        client.succeed(compose_command + " up -d", timeout=60)

    def container_network_instance():
        properties = client.succeed(
            "systemctl show site-container-network.service -p ActiveState,SubState,InvocationID,MainPID,NRestarts"
        )
        state = dict(line.split("=", 1) for line in properties.splitlines())
        assert state["ActiveState"] == "active" and state["SubState"] == "running", state
        assert state["InvocationID"] and int(state["MainPID"]) > 0, state
        return state["InvocationID"], int(state["MainPID"]), int(state["NRestarts"])

    def container_web(*, ipv6=False):
        checks = [
            command + " sh -c " + shlex.quote(
                f'observed=$(curl -4 --noproxy "*" --max-time 6 -sSf http://{name}:18080/container) && test "$observed" = {source}'
            )
            for command in ("docker exec ordinary", compose_exec)
            for name, source in (("web.direct.test", "192.168.1.10"), ("web.proxy.test", "192.168.1.20"),
                                 ("198.51.100.30", "192.168.1.20"))
        ]
        if ipv6:
            checks.append(
                compose_exec + " sh -c " + shlex.quote(
                    'observed=$(curl -6 --noproxy "*" --max-time 6 -sSf "http://[2001:db8:2::30]:18080/container") && test "$observed" = 2001:db8:10::20'
                )
            )
        container_request(
            client,
            'pids=""; '
            + " ".join(f'({check}) & pids="$pids $!";' for check in checks)
            + ' rc=0; for pid in $pids; do wait "$pid" || rc=1; done; exit "$rc"',
        )

    def container_blocked_checks(probe):
        client.wait_until_succeeds(
            "test \"$(docker inspect -f '{{.State.Running}}' ordinary 2>/dev/null)\" = true && "
            f"app_id=$({compose_command} ps -q app) && test -n \"$app_id\" && "
            "test \"$(docker inspect -f '{{.State.Running}}' \"$app_id\" 2>/dev/null)\" = true",
            timeout=60,
        )
        return [
            command + " sh -c " + shlex.quote(probe(origin, "198.51.100.30", timeout=4))
            for origin, command in (("docker", "docker exec ordinary"), ("compose", compose_exec))
        ]

    harness = helpers["NetworkHarness"](
        continuous_probes="${common.continuousProbes}",
        client=client,
        target=target,
        upstream=upstream,
        runtime=runtime,
        ca_cert="${common.tlsCA}",
        container_healthy=lambda: container_web(ipv6=True),
        container_blocked=container_blocked_checks,
        command_runner=container_request,
    )

    with runtime["scenario"](harness.guests(), harness.default_captures):
        def container_local(address="192.168.1.10"):
            container_request(client, compose_exec + " curl --max-time 6 -fsS http://web:8080 | grep -Fx 'container service'")
            for host in ("127.0.0.1", address):
                container_request(client, "curl --max-time 6 -fsS http://" + host + ":18084 | grep -Fx 'container service'")
            gateway = client.succeed("docker inspect ordinary --format '{{.NetworkSettings.Networks.bridge.Gateway}}'").strip()
            source = client.succeed("docker inspect ordinary --format '{{.NetworkSettings.Networks.bridge.IPAddress}}'").strip()
            container_request(client, f"docker exec ordinary curl --max-time 6 -fsS http://{gateway}:18080/host | grep -Fx {source}")
            container_request(
                client,
                udp_probe_cmd(gateway, 18081, source, netns_pid_cmd="docker inspect -f '{{.State.Pid}}' ordinary"),
            )
            custom = client.succeed(compose_command + " ps -q app").strip()
            network = json.loads(client.succeed("docker inspect " + custom))[0]["NetworkSettings"]["Networks"]
            custom_network = next(iter(network.values()))
            for command, endpoint, expected in (
                (compose_exec, custom_network["Gateway"], custom_network["IPAddress"]),
                ("docker exec ordinary", address, source),
            ):
                container_request(client, f"{command} curl --max-time 6 -fsS http://{endpoint}:18080/host | grep -Fx {expected}")
            container_request(
                client,
                udp_probe_cmd(
                    custom_network["Gateway"],
                    18081,
                    custom_network["IPAddress"],
                    netns_pid_cmd="docker inspect -f '{{.State.Pid}}' " + shlex.quote(custom),
                ),
            )
            harness.intercepted_dns(client, "web.proxy.test", ["", "docker exec ordinary ", compose_exec + " "])

        def cache_fields(text):
            return dict(line.split(": ", 1) for line in text.splitlines() if ": " in line)

        def fetch_cache_path(prefix, uri, narinfo, store_path, nar_hash):
            fields = cache_fields(client.wait_until_succeeds(
                f"{prefix}curl --max-time 15 -fsS {uri}/{narinfo}", timeout=60,
            ))
            assert fields["StorePath"] == store_path, fields
            nar_url = uri + "/" + fields["URL"]
            command = "set -eu; curl --max-time 15 -fsS " + shlex.quote(nar_url) + " -o /tmp/cache-payload.nar.zst; "
            command += "zstd -dc /tmp/cache-payload.nar.zst | sha256sum | cut -d' ' -f1 | grep -Fx " + nar_hash
            container_request(client, prefix + "sh -c " + shlex.quote(command))
            return fields["Sig"]

        def container_upload():
            client.succeed(
                "rm -rf /run/ncps-export",
                "umask 077; python3 ${cacheKey} ${uploadPublicKey} devcontainer-ncps-vm-fixture-v1 > /run/ncps-upload-key",
                "echo 'container upload' > /run/ncps-payload",
            )

            # Both paths reference the same NAR, so a missing blob cannot explain a rejection.
            def export_path(name, options):
                path = client.succeed(f"nix store add --name {name} /run/ncps-payload").strip()
                client.succeed(f"nix copy --to 'file:///run/ncps-export?compression=zstd{options}' {path}")
                return path, path.removeprefix("/nix/store/")[:32] + ".narinfo"

            path, signed = export_path("ncps-signed", "&secret-key=/run/ncps-upload-key")
            _, unsigned = export_path("ncps-unsigned", "")
            fields = cache_fields(client.succeed(f"cat /run/ncps-export/{signed}"))
            unsigned_fields = cache_fields(client.succeed(f"cat /run/ncps-export/{unsigned}"))
            assert fields["Sig"].startswith("devcontainer-local-1:"), fields
            assert "Sig" not in unsigned_fields and unsigned_fields["URL"] == fields["URL"], unsigned_fields
            file_nix32 = fields["FileHash"].removeprefix("sha256:")
            client.succeed("docker exec ordinary rm -rf /tmp/ncps-export && docker cp /run/ncps-export ordinary:/tmp/ncps-export")

            def put(relative):
                response = client.succeed(
                    f"docker exec ordinary curl --max-time 15 -sS -T /tmp/ncps-export/{relative} "
                    f"-w '\\n%{{http_code}}' ${caches.sharedCache.uri}/upload/{relative}"
                )
                body, _, code = response.rstrip().rpartition("\n")
                return int(code), body

            for relative in (f"nar/{file_nix32}.nar.zst", signed):
                status, body = put(relative)
                assert 200 <= status < 300, (relative, status, body)
            status, body = put(unsigned)
            # ncps 0.10.1 reports an untrusted signature as HTTP 500.
            assert 400 <= status < 500 or (status == 500 and "no trusted signature" in body), (status, body)
            missing = client.succeed(
                compose_exec + " curl --max-time 15 -sS -o /dev/null -w '%{http_code}' "
                + f"${caches.sharedCache.uri}/{unsigned}"
            )
            assert missing.strip() == "404", missing
            nar_hash = client.succeed("nix hash path --type sha256 --base16 " + path).strip()
            signature = fetch_cache_path(compose_exec + " ", "${caches.sharedCache.uri}", signed, path, nar_hash)
            assert signature == fields["Sig"], signature

        def shared_cache(cache_nar_hash):
            client.wait_for_unit("oranc.service")
            upstream_sig = fetch_cache_path("", "${cacheURI}", "${cacheNarinfo}", "${cachePayload}", cache_nar_hash)
            assert upstream_sig.startswith("network-cache-test:"), upstream_sig
            status, opened = client.execute(
                "docker exec ordinary curl --noproxy '*' --max-time 4 -s -o /dev/null -w '%{num_connects}' "
                "http://${caches.bridgeAddress}:${toString caches.project.port}/nix-cache-info"
            )
            assert status in (7, 28) and opened.strip() == "0", (status, opened)

            client.wait_for_unit("harmonia.socket")
            client.wait_for_unit("harmonia.service")
            cache_info = client.succeed("curl --max-time 5 -fsS ${caches.hostStore.uri}/nix-cache-info")
            info_fields = cache_fields(cache_info)
            assert info_fields.get("StoreDir") == "/nix/store" and info_fields.get("Priority") == "${toString caches.hostStore.priority}", info_fields
            system_path = client.succeed("readlink -f /run/current-system").strip()
            system_hash = system_path.removeprefix("/nix/store/")[:32]
            containers = ("docker exec ordinary ", compose_exec + " ")
            for prefix in ("", *containers):
                store_fields = cache_fields(client.succeed(
                    f"{prefix}curl --max-time 10 -fsS ${caches.hostStore.uri}/{system_hash}.narinfo"
                ))
                assert store_fields["StorePath"] == system_path, store_fields
                store_nar_url = "${caches.hostStore.uri}/" + store_fields["URL"]
                command = "set -eu; curl --max-time 15 -fsS -H 'Accept-Encoding: zstd' " + shlex.quote(store_nar_url) + " -o /tmp/host-store.nar.zst; "
                command += "test -s /tmp/host-store.nar.zst"
                container_request(client, prefix + "sh -c " + shlex.quote(command))

            client.wait_for_unit("ncps.service")
            for prefix in containers:
                signature = fetch_cache_path(
                    prefix, "${caches.sharedCache.uri}", "${cacheNarinfo}", "${cachePayload}", cache_nar_hash,
                )
                assert signature == upstream_sig, signature
            container_upload()

            target.succeed("ip route replace ${caches.bridgeAddress}/32 via 192.168.1.10 dev eth1")
            try:
                for source in ("192.168.1.30", "192.0.2.30"):
                    for port in (${toString caches.hostStore.port}, ${toString caches.sharedCache.port}):
                        harness.blocked_ingress(target, source, "${caches.bridgeAddress}", port, path="/nix-cache-info")
                harness.audit_ingress()
            finally:
                target.execute("ip route del ${caches.bridgeAddress}/32 via 192.168.1.10 dev eth1")
            harness.user(
                "set -eu; cd ~/.local/state/devcontainers/cache; mkdir -p -m700 fixture unrelated; "
                "echo expired > fixture/stale; echo current > fixture/keep; echo unrelated > unrelated/stale"
            )
            client.succeed("systemctl start site-devcontainer-cache-prune.service", timeout=60)
            harness.user(
                "set -eu; cd ~/.local/state/devcontainers/cache; test ! -e fixture/stale; "
                "grep -Fx current fixture/keep; grep -Fx unrelated unrelated/stale"
            )

        def local_access():
            target.succeed("curl --noproxy '*' --max-time 6 -fsS http://192.168.1.10:18080/lan | grep -Fx 192.168.1.30")
            target.succeed(udp_probe_cmd("192.168.1.10", 18081, "192.168.1.30", payload="lan"))
            target.succeed(udp_probe_cmd("192.168.1.10", 18081, "192.0.2.30", payload="public", source_ip="192.0.2.30"))
            target.succeed("curl --noproxy '*' --max-time 6 -fsS http://192.168.1.10:18084 | grep -Fx 'container service'")
            target.succeed("curl --interface 192.0.2.30 --noproxy '*' --max-time 6 -fsS http://192.168.1.10:18085 | grep -Fx 'container service'")
            for port in (18080, 18084):
                harness.blocked_ingress(target, "192.0.2.30", "192.168.1.10", port)
            harness.blocked_ingress(target, "192.0.2.30", "192.168.1.10", 10800, proxy=True)

            # Lightweight TCP/UDP firewall & verified broadcast delivery on KDE Connect's 1714-1764 range.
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
            token = f"kdeconnect-discover-{time.monotonic_ns()}"
            harness.user(
                "python3 -c "
                + shlex.quote(
                    "import socket; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); "
                    "s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1); "
                    f"assert s.sendto({token.encode()!r}, ('255.255.255.255', 1716)) == {len(token)}"
                )
            )
            target.wait_until_succeeds(
                "python3 -c "
                + shlex.quote(
                    "import json; from pathlib import Path; "
                    "p = Path('/run/target-kdeconnect.jsonl'); "
                    "rows = [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []; "
                    f"assert any(r['peer'] == '192.168.1.10' and r['dst'] == '255.255.255.255' and r['data'] == {token!r} for r in rows), rows"
                ),
                timeout=15,
            )
            for wan_node, wan_ip in ((target, "192.0.2.30"), (upstream, "203.0.113.20")):
                harness.blocked_ingress(wan_node, wan_ip, "192.168.1.10", 1716)
                harness.blocked_ingress(wan_node, wan_ip, "192.168.1.10", 1716, udp=True)
            harness.audit_ingress()

        notifications = runpy.run_path("${./notifications.py}")
        bark = notifications["NetworkNotifications"](
            client, target, upstream, python="${notificationPackages.python}/bin/python3",
            curl="${pkgs.curl}/bin/curl", ca="${notification.ca}",
        )

        def local_ipv4_healthy():
            client.wait_until_succeeds("network-ipv6 status", timeout=60)
            harness.ipv4_only_node_healthy(client)
            if harness.containers_active:
                container_web(ipv6=False)
                client.succeed(compose_exec + " sh -c " + shlex.quote(
                    harness.blocked_http("compose", "[2001:db8:2::30]", timeout=4)
                ))
            harness.traffic_checkpoint("ipv4")

        harness.start_infrastructure()
        target.wait_for_unit("docker-registry.service")
        target.wait_for_unit("notification-fixture.service")
        target.wait_for_unit("lan-discovery-recorder.service")
        target.wait_until_succeeds("ss -Hlun 'sport = :1716' | grep -q .", timeout=30)

        target.succeed(
            "umask 077; python3 ${cacheKey} ${upstreamPublicKey} network-local-oranc-fixture-v1 > /run/cache-signing-key"
        )
        publisher = (
            'ORANC_SIGNING_KEY="$(cat /run/cache-signing-key)" '
            "${oranc}/bin/oranc push --registry cache.test.nix:5000 --repository synthetic/network-cache "
            "--no-closure --parallel 1 --zstd-level 3"
        )
        target.succeed(publisher + " initialize --priority 41")
        target.succeed(publisher + " <<'PATHS'\n${cachePayload}\nPATHS")
        cache_nar_hash = target.succeed("nix hash path --type sha256 --base16 ${cachePayload}").strip()

        harness.start_client()
        client.wait_for_unit("lan-discovery-probe.service")
        client.wait_for_open_port(1716)
        client.wait_for_unit("tailscaled.service")
        client.wait_until_succeeds("test -e /sys/class/net/tailscale0", timeout=30)

        with subtest("cold boot waits for credentials and ignores an addressless physical default"):
            client.wait_for_unit("multi-user.target")
            client.succeed("test ! -e /run/provider.json")
            harness.proxy_inactive()
            harness.blocked(hold=True)
            client.succeed("ip link set eth2 up", "ip -4 route add default dev eth2 metric 1")
            try:
                client.succeed("test -e /sys/class/net/eth2/device && test -z \"$(ip -4 -o addr show dev eth2 scope global)\"")
                probe = "import sys; sys.path.insert(0, '${../../scripts/network}'); import underlay; assert underlay.observe()['interface'] == 'eth1'"
                client.succeed("python3 -c " + shlex.quote(probe))
            finally:
                client.succeed("ip -4 route del default dev eth2 metric 1")

        provider = make_provider("${common.tlsCA}")
        provider_text = harness.apply_initial_provider(provider, checks)
        harness.healthy()

        client.wait_until_succeeds(
            "systemctl is-active chronyd.service && chronyc -n sources | grep -F '192.0.2.30'",
            timeout=60,
        )
        harness.user("dig @127.0.0.1 -p 5300 +short cache.nixos.org A | grep -Fx 198.51.100.30")
        assert harness.http("cache.nixos.org") in {"192.168.1.20", "2001:db8:10::20"}
        dns_log = "journalctl --namespace=network -u site-dns-events -o cat --no-pager | network-dns-log --name "
        harness.check_log(checks, dns_log + "cache.nixos.org", "40-purpose-", retry=retry)

        container_start()
        runpy.run_path("${./network_exclude.py}")["run"](client, target, container_request)
        harness.containers_active = True
        container_web(ipv6=True)
        container_local()
        shared_cache(cache_nar_hash)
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
        harness.intercepted_dns(client, "web.proxy.test", ["", compose_exec + " "], dual=True)
        assert client.succeed(
            "curl -6 --noproxy '*' --cacert ${common.tlsCA} --max-time 10 -fsS https://proxy.test.nix:18087/dual"
        ).strip() in {"192.168.1.20", "2001:db8:10::20"}

        bark.startup("首次启动通知")
        notifications["check_notification_containers"](client, checks)
        client.succeed("systemctl stop site-notification-network.service")
        notification_network = client.succeed("docker network inspect -f '{{.Id}}' site-notifications")
        before_prune = container_network_instance()
        client.succeed("docker network create disposable-workflow && systemctl start docker-prune.service", timeout=120)
        client.fail("docker network inspect disposable-workflow")
        assert client.succeed("docker network inspect -f '{{.Id}}' site-notifications") == notification_network
        container_local()
        container_web(ipv6=True)
        after_prune = container_network_instance()
        assert after_prune == before_prune, (before_prune, after_prune)
        client.succeed("systemctl start site-notification-network.service", timeout=120)
        bark.check_notification_recovery("分流出口通知", checks, ready_timeout=180, send_timeout=180)

        with subtest("Docker bridges and unauthenticated Tailscale follow network-ipv6 mode transitions"):
            harness.traffic_checkpoint("transition")
            harness.set_ipv6("underlay")
            client.succeed(
                "test $(sysctl -n net.ipv6.conf.eth1.disable_ipv6) = 0",
                "test $(sysctl -n net.ipv6.conf.tailscale0.disable_ipv6) = 1",
                "test $(sysctl -n net.ipv6.conf.docker0.disable_ipv6) = 1",
            )
            local_ipv4_healthy()
            harness.traffic_checkpoint("transition")
            harness.set_ipv6("off")
            client.succeed(
                "test $(sysctl -n net.ipv6.conf.eth1.disable_ipv6) = 1",
                "test $(sysctl -n net.ipv6.conf.tailscale0.disable_ipv6) = 1",
                "test $(sysctl -n net.ipv6.conf.docker0.disable_ipv6) = 1",
            )
            local_ipv4_healthy()
            harness.set_ipv6("on")
            client.succeed(
                "test $(sysctl -n net.ipv6.conf.eth1.disable_ipv6) = 0",
                "test $(sysctl -n net.ipv6.conf.tailscale0.disable_ipv6) = 0",
                "test $(sysctl -n net.ipv6.conf.docker0.disable_ipv6) = 0",
            )
            harness.healthy()

        harness.traffic_checkpoint("transition")
        client.succeed("systemctl restart docker")
        bark.check_notification_recovery("容器服务恢复", checks, ready_timeout=90, send_timeout=120)
        harness.healthy()
        container_local()
        local_access()
        client.succeed(compose_command + " down; " + compose_command + " up -d", timeout=60)
        container_local()
        container_web(ipv6=True)
        shared_cache(cache_nar_hash)

        with subtest("First Bark call and network traffic after a Tailscale crash and a clean stop"):
            def wait_for_tailscaled():
                client.wait_for_unit("tailscaled.service")
                client.wait_until_succeeds(
                    'pid=$(systemctl show tailscaled -p MainPID --value) && test "$pid" -gt 0 && '
                    'kill -0 "$pid" && test -e /sys/class/net/tailscale0',
                    timeout=30,
                )

            try:
                client.succeed(
                    "mkdir -p /run/systemd/system/tailscaled.service.d && "
                    "printf '[Service]\\nRestart=no\\n' > /run/systemd/system/tailscaled.service.d/crash-test.conf && "
                    "systemctl daemon-reload"
                )
                wait_for_tailscaled()
                client.succeed("systemctl kill -s SIGKILL --kill-whom=main tailscaled")
                client.wait_until_succeeds("test $(systemctl show tailscaled -p ActiveState --value) = failed", timeout=30)
                result = client.succeed("systemctl show tailscaled -p Result,ExecMainStatus")
                assert set(result.splitlines()) == {"Result=signal", "ExecMainStatus=9"}, result
                bark.send("Tailscale崩溃后首次通知", timeout=120)
                client.succeed("systemctl is-active sing-box")
                harness.healthy()
                harness.intercepted_dns(client, "web.proxy.test", ["", "docker exec ordinary ", compose_exec + " "], dual=True)

                client.succeed("systemctl reset-failed tailscaled && systemctl start tailscaled")
                wait_for_tailscaled()
                client.succeed("systemctl stop tailscaled")
                result = client.succeed("systemctl show tailscaled -p ActiveState,Result,MainPID")
                assert set(result.splitlines()) == {"ActiveState=inactive", "Result=success", "MainPID=0"}, result
                bark.send("Tailscale正常停止后首次通知", timeout=120)
                harness.healthy()
                container_local()
            finally:
                with runtime["cleanup_step"]("restoring tailscaled"):
                    client.succeed(
                        "rm -f /run/systemd/system/tailscaled.service.d/crash-test.conf && "
                        "systemctl daemon-reload && systemctl reset-failed tailscaled && systemctl start tailscaled"
                    )
                    wait_for_tailscaled()
            harness.healthy()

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

            def dns_processes():
                aliases = json.loads(client.succeed("cat /run/site-network-policy/current/dns-groups.json"))
                groups = (aliases["cn"], aliases["global"])
                assert groups[0] != groups[1] and all(aliases[name] == name for name in groups), groups
                units = ["site-dns", *("site-dns-race-" + name for name in groups)]
                output = client.succeed("systemctl show -p MainPID --value " + shlex.join(units))
                pids = tuple(map(int, output.split()))
                assert len(pids) == len(units) and min(pids) > 0, (units, pids)
                return pids

            dns_pids = dns_processes()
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
            checks.expect(dns_processes() == dns_pids, "restart", "connection update")

            client.succeed(
                "mv /var/lib/network-policy/connection.d/03-work.jsonc /var/lib/network-policy/connection.d/60-work.jsonc; "
                "network-policy apply"
            )
            harness.healthy()
            assert harness.http("live.policy.example") in {"192.168.1.10", "2001:db8:10::10"}
            client.succeed("rm /var/lib/network-policy/connection.d/60-work.jsonc; network-policy apply")

            reject_override = {"rules": [{"domain": "live.policy.example", "action": "reject"}]}
            client.succeed(
                "printf '%s' " + shlex.quote(json.dumps(reject_override)) + " > /var/lib/network-policy/route.d/05-local.json; "
                "network-policy apply"
            )
            harness.healthy()
            harness.user("dig live.policy.example | grep NXDOMAIN")

            provider["outbounds"][0]["tag"] = "synthetic"
            provider_text = format_provider_text(provider)
            client.succeed(
                "rm -f /var/lib/network-policy/route.d/05-local.json; "
                "echo " + provider_text + " > /run/provider.json; "
                "network-policy apply"
            )
            harness.healthy()

            same_ip_split = {
                "rules": [
                    {"domain": "foo.proxy.test", "outbound": "direct"},
                    {"domain": "bar.proxy.test", "outbound": "synthetic"},
                ]
            }
            client.succeed(
                "printf '%s' " + shlex.quote(json.dumps(same_ip_split)) + " > /var/lib/network-policy/connection.d/04-fakeip.json; "
                "network-policy apply"
            )
            harness.healthy()
            for name in ("foo.proxy.test", "bar.proxy.test"):
                harness.user(f"dig @127.0.0.1 -p 5300 +short {name} A | grep -Fx 198.51.100.30")
            for kind in ("A", "AAAA"):
                first, second = (fake_address(client, name, kind) for name in ("foo.proxy.test", "bar.proxy.test"))
                assert first != second
                harness.opaque_egress(first, {"192.168.1.10", "2001:db8:10::10"})
                harness.opaque_egress(second, {"192.168.1.20", "2001:db8:10::20"})
            client.succeed("rm /var/lib/network-policy/connection.d/04-fakeip.json; network-policy apply")

            exclusions = {"domain": ["real.proxy.test"], "domain_suffix": ["native.proxy.test"]}
            client.succeed(
                "printf '%s' " + shlex.quote(json.dumps(exclusions)) + " > /var/lib/network-policy/fakeip-exclude.jsonc; "
                "network-policy apply"
            )
            harness.healthy()
            for name in ("real.proxy.test", "app.native.proxy.test"):
                harness.user(f"dig +short {name} A | grep -Fx 198.51.100.30")
                assert harness.http(name) in {"192.168.1.20", "2001:db8:10::20"}
            dns_pids = dns_processes()

            harness.user("dig blocked.test | grep NXDOMAIN")
            harness.user(harness.blocked_http("desktop", "blocked.test", errors=(6,)))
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
                checks.expect(dns_processes() == dns_pids, "restart", "proxy recovery")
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
            code, activation_failure = client.execute("network-policy apply 2>&1")
            assert code == 1, code
            diagnostic = json.loads(client.succeed("cat /run/site-network-policy/last-error.json"))
            assert diagnostic["phase"] == "policy activation" and "sing-box.service" in diagnostic["summary"], diagnostic
            checks.expect("sing-box.service" in activation_failure, "status", "activation failure")
            assert generation == client.succeed("readlink /run/site-network-policy/current")
            assert credential == client.succeed("sha256sum /run/site-network-policy/current/provider.json")
            checks.expect(dns_processes() == dns_pids, "restart", "activation rollback")
            client.succeed("echo " + provider_text + " > /run/provider.json")
            harness.healthy()

        # Journal namespace isolation and same-day maxsize 16M Mullvad log rotation.
        client.succeed("printf '%s\\n' backup-history-fixture | systemd-cat -t backup-history-fixture")
        client.succeed("printf '%s\\n' network-history-fixture | systemd-cat --namespace=network -t network-history-fixture")
        namespaces = client.succeed("systemctl show -p LogNamespace --value site-dns-events site-dns-race-cn sing-box")
        assert namespaces.split() == ["network"] * 3, namespaces
        harness.user("dig @127.0.0.1 -p 5300 +short direct.test A | grep -Fx 192.0.2.30")
        harness.check_log(checks, dns_log + "direct.test", "40-fixture.json/rules/0", retry=retry)
        harness.check_log(checks, "journalctl --namespace=network -u site-dns-race-cn -o cat --no-pager", "direct.test", retry=retry)
        client.succeed(
            "python3 -c 'import dns.message,dns.query; from pathlib import Path; "
            "r=dns.query.tcp(dns.message.make_query(\"large.direct.test\",\"TXT\"),\"127.0.0.1\",port=5300); "
            "assert r.answer[0][0].strings==(b\"x\"*200,)*200; "
            "Path(\"/run/large-answer.wire\").write_bytes(r.to_wire(max_size=65535))'"
        )
        harness.check_log(
            checks, dns_log + "large.direct.test | "
            "python3 -c 'import sys,json,dns.message; from pathlib import Path; "
            "expected=dns.message.from_wire(Path(\"/run/large-answer.wire\").read_bytes()).answer; "
            "events=[json.loads(line) for line in sys.stdin]; "
            "print(any(e[\"identity\"]==\"dnsdist-client\" and dns.message.from_text(e[\"dns\"]).answer==expected for e in events))'",
            "True", retry=retry,
        )
        harness.check_log(checks, "journalctl --namespace=network -u sing-box -o cat --no-pager", "DEBUG")
        harness.check_log(checks, "journalctl -u mullvad-daemon -o cat --no-pager", "DEBUG", feature="mullvad_log")

        def rotate():
            code, _ = client.execute("systemctl start site-network-logrotate")
            if code:
                assert code == 1, code
                result = client.succeed("systemctl show site-network-logrotate -p Result -p ExecMainStatus")
                assert set(result.split()) == {"Result=exit-code", "ExecMainStatus=1"}, result
                checks.expect(False, "mullvad_log", "logrotate service")
                client.succeed("systemctl reset-failed site-network-logrotate")

        def check_archive(command):
            code, _ = client.execute(command + " /var/log/mullvad-vpn/daemon.log.1.gz")
            assert code in (0, 1), code
            checks.expect(code == 0, "mullvad_log", command)

        pids = client.succeed("systemctl show mullvad-daemon sing-box site-dns -p MainPID")
        rotate()
        check_archive("test ! -e")
        client.succeed(
            "python3 -c 'from pathlib import Path; p=Path(\"/var/log/mullvad-vpn/daemon.log\"); "
            "p.open(\"a\").write(\"rotation-fixture\\n\" * 1200000)'"
        )
        rotate()
        check_archive("gzip -t")
        harness.healthy()
        assert pids == client.succeed("systemctl show mullvad-daemon sing-box site-dns -p MainPID")
        client.succeed("journalctl --namespace=network --sync", "journalctl --namespace=network --rotate")
        client.succeed("journalctl -t backup-history-fixture -o cat --no-pager | grep -Fx backup-history-fixture")
        network_history = "journalctl --namespace=network -t network-history-fixture -o cat --no-pager | grep -Fx network-history-fixture"
        client.succeed(network_history)
        assert not client.succeed("journalctl -q _SYSTEMD_UNIT=site-dns-events.service + SYSLOG_IDENTIFIER=network-history-fixture -o cat --no-pager").strip()
        harness.user("dig @127.0.0.1 -p 5300 +short after-rotation.direct.test A | grep -Fx 192.0.2.30")
        harness.check_log(checks, dns_log + "after-rotation.direct.test", "192.0.2.30", retry=retry)
        harness.user("dig +tcp @127.0.0.1 -p 5300 +short direct.test A | grep -Fx 192.0.2.30")
        upstream.succeed("python3 -c " + shlex.quote(
            "import errno, socket; s=socket.socket(); s.settimeout(2); "
            "result=s.connect_ex(('192.168.1.10',5300)); assert result == errno.ECONNREFUSED, result"
        ))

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
                    code = f"import errno, socket; s=socket.socket(socket.{family}, socket.SOCK_DGRAM); s.settimeout(3); "
                    code += f"s.bind(({source!r},19081)); address=({destination!r},18081)\n"
                    command = "python3 -c " + shlex.quote(
                        code + f"s.sendto(b'excluded-port-reuse', address); assert s.recv(100).decode()=={source!r}"
                    )
                    client.succeed("mullvad-exclude setpriv --reuid=desktop --regid=desktop --init-groups " + command)
                    harness.user("python3 -c " + shlex.quote(
                        code + f"try: s.sendto(b'/blocked/port-reuse/{family}', address)\n"
                        "except PermissionError as error: assert error.errno == errno.EPERM, error\n"
                        "else: raise AssertionError('ordinary sender reused an excluded socket tuple')"
                    ))
                harness.sync_observations(10)
            client.succeed("systemctl --no-block start " + unit)
            client.succeed("systemctl --no-block restart site-network-connect sing-box")
            harness.healthy()

        link_changes = (("NetworkManager profile changes", False), ("carrier loss", True))

        def wait_for_carrier(value):
            client.wait_until_succeeds(f"grep -Fx {value} /sys/class/net/eth1/carrier", timeout=30)

        def verify_link_down(cable):
            if cable:
                wait_for_carrier(0)
            harness.offline_underlay()
            harness.proxy_inactive()
            harness.blocked(hold=True)

        for change, cable in link_changes:
            with subtest(f"manual disconnect survives {change}"):
                offline = harness.disconnect("network-lockdown disconnect")
                harness.proxy_inactive()
                harness.blocked(hold=True)
                if cable:
                    wait_for_carrier(1)
                    client.block()
                else:
                    client.succeed("nmcli connection down underlay")
                verify_link_down(cable)
                harness.verify_blocked(offline)
                if cable:
                    client.unblock()
                    wait_for_carrier(1)
                else:
                    client.succeed("nmcli connection up underlay")
                harness.ready_underlay()
                if not cable:
                    client.succeed("network-policy reconcile-runtime")
                harness.proxy_inactive()
                harness.disconnected(checks)
                checks.expect("Connection intent: disconnected" in client.succeed("network-policy status").splitlines(),
                              "status", "connection intent")
                harness.blocked(hold=True)
                harness.reconnect("network-lockdown connect", offline)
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
                assert status in (7, 28) or (status == 0 and observed == "192.168.1.20"), (status, observed)
                client.succeed("ip link delete wg0-mullvad || test ! -e /sys/class/net/wg0-mullvad")
                harness.blocked()
            finally:
                client.succeed("rm -f /run/systemd/system/mullvad-daemon.service.d/crash-test.conf; systemctl daemon-reload")
                client.succeed("systemctl restart mullvad-daemon site-network-connect")
        harness.healthy()

        for change, cable in link_changes:
            with subtest(f"automatic recovery after {change}"):
                if cable:
                    wait_for_carrier(1)
                connected = harness.traffic_checkpoint("before-link-loss")
                before = harness.arrival_count()
                eth1 = None
                if cable:
                    eth1 = harness.unplug()
                    offline = harness.arrival_count()
                else:
                    offline = harness.disconnect("nmcli connection down underlay")
                stopping = harness.traffic_checkpoint("carrier-loss" if cable else "link-loss")
                verify_link_down(cable)
                harness.reconnect(
                    client.unblock if cable else "nmcli connection up underlay",
                    offline, before=before, resumable=(connected, stopping), eth1=eth1,
                )
                if cable:
                    wait_for_carrier(1)
                harness.ready_underlay()
                harness.healthy()

        persistent = {"rules": [{"domain": "persisted.policy.example", "outbound": "direct"}]}
        client.succeed(
            "printf '%s' " + shlex.quote(json.dumps(persistent)) + " > /var/lib/network-policy/route.d/05-local.json; "
            "network-policy apply"
        )
        client.succeed("journalctl --namespace=network --sync; journalctl --sync")

        harness.audit_ingress()
        for preserve_fakeip in (True, False):
            harness.set_ipv6("on")
            harness.healthy()
            harness.opaque_egress(persistent_fake4, {"192.168.1.10", "2001:db8:10::10"})
            harness.opaque_egress(persistent_fake6, {"192.168.1.10", "2001:db8:10::10"})
            harness.traffic_checkpoint("power-transition")
            runtime["release_guest"](client, crash=not preserve_fakeip)
            harness.boot_client()
            client.wait_for_unit("multi-user.target")
            client.wait_for_unit("lan-discovery-probe.service")
            client.wait_for_open_port(1716)
            client.wait_for_unit("tailscaled.service")
            client.wait_until_succeeds("test -e /sys/class/net/tailscale0", timeout=30)
            client.wait_for_unit("site-network-exclude-dns.service")
            harness.boot_underlay(checks)
            assert harness.user("network-exclude dig +time=3 +tries=1 +short web.proxy.test A").strip() == "198.51.100.30"
            client.succeed(network_history)
            harness.check_log(checks, dns_log + "after-rotation.direct.test", "192.0.2.30")
            client.succeed("journalctl -t backup-history-fixture -o cat --no-pager | grep -Fx backup-history-fixture")
            check_archive("test -s")
            harness.proxy_inactive()
            harness.blocked(hold=True)
            harness.ready_underlay()
            harness.activate_provider(provider_text)
            local_ipv4_healthy()
            harness.set_ipv6("on")
            harness.healthy()
            client.succeed("network-ipv6 status")
            container_local()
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

        harness.audit_final_observations()
  '';
}
