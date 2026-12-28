{ inputs }:
{
  pkgs,
  lib,
  nodes,
  ...
}:
let
  ssh = import (pkgs.path + "/nixos/tests/ssh-keys.nix") pkgs;
  tls = import (pkgs.path + "/nixos/tests/nginx/proxyprotocol/snakeoil-certs.nix");
  cert = tls."*.test.nix".cert;
  key = tls."*.test.nix".key;
  python = pkgs.python3.withPackages (p: [
    p.pyyaml
    p.dnspython
    p.h2
  ]);
  dockerImage = pkgs.dockerTools.buildImage {
    name = "vps-network";
    tag = "test";
    copyToRoot = pkgs.buildEnv {
      name = "vps-network-root";
      paths = [
        pkgs.busybox
        (pkgs.writeTextDir "www/index.html" "vps container")
      ];
      pathsToLink = [
        "/bin"
        "/www"
      ];
    };
    config.Cmd = [
      "/bin/httpd"
      "-f"
      "-p"
      "8080"
      "-h"
      "/www"
    ];
  };
  source = lib.fileset.toSource {
    root = ../..;
    fileset = lib.fileset.unions [
      ../../scripts/vps
      ../../scripts/network/provider_groups.py
      ../../scripts/network/purposes.py
      ../../workers
      ../../data/network
      ../../nix/vps.nix
      ../../modules/vps
      ../../profiles/vps
      ../../lib/nts-servers.nix
      ../../lib/service-hardening.nix
      ../../data/secrets/vps.example.yaml
      ../__init__.py
      ../fixtures/__init__.py
      ../fixtures/vps.py
      ../fixtures/vps_dns.py
      ../fixtures/vps_certificate.py
      ../fixtures/vps_http_origin.py
      ../fixtures/vm_network_fixture.py
      ../fixtures/dns_fixture.py
      ../fixtures/network_fixture.py
      ../integration/wrangler.py
    ];
  };
  keys = pkgs.runCommand "vps-public-test-keys" { nativeBuildInputs = [ pkgs.wireguard-tools ]; } ''
    mkdir $out
    cp ${ssh.snakeOilEd25519PrivateKey} $out/ssh
    printf '%s\n' '${ssh.snakeOilEd25519PublicKey}' > $out/ssh.pub
    cp ${tls.ca.cert} $out/ca.crt
    printf '%s\n' 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAEE=' > $out/wg-client
    printf '%s\n' 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAEI=' > $out/wg-server
    wg pubkey < $out/wg-client > $out/wg-client.pub
    wg pubkey < $out/wg-server > $out/wg-server.pub
  '';
  credentials = pkgs.runCommand "vps-public-test-context" { nativeBuildInputs = [ python ]; } ''
    mkdir $out
    PYTHONPATH=${source} python3 -m tests.fixtures.vps ${source} ${keys} $out
  '';
  metadata = {
    nodes = lib.genAttrs [ "edge" "west" ] (name: {
      address = if name == "edge" then "192.0.2.10" else "192.0.2.11";
      serverName = "${name}.test.nix";
      uefi = name == "west";
      dhcp = name == "west";
      gateway = "192.0.2.30";
      addresses = lib.optional (name == "edge") "192.0.2.10/24";
      nameservers = [
        "192.0.2.30#dns.test.nix"
        "192.0.2.31#dns.test.nix"
      ];
      sshHost = "deploy-${name}";
      sshServer = {
        rootAuthorizedKeys = [ ssh.snakeOilEd25519PublicKey ];
        port = if name == "edge" then 2222 else 22022;
      };
      udpPort = if name == "edge" then 20000 else 20001;
      release = "v1";
      modules =
        if name == "edge" then [ "modules/vps/docker.nix" ] else [ "modules/vps/http-origin.nix" ];
      certificateId = "fixture";
      web = lib.optionalAttrs (name == "west") { "app.test.nix" = "http://127.0.0.1:18090"; };
    });
  };
  sshConfig = pkgs.writeText "vps-maintenance-ssh.conf" (
    lib.concatStringsSep "\n" (
      lib.mapAttrsToList (_: node: ''
        Host ${node.sshHost}
          HostName ${node.address}
          Port ${toString node.sshServer.port}
          User root
          IdentityFile /root/.ssh/vps-deploy
          IdentitiesOnly yes
          ProxyCommand ${pkgs.netcat-openbsd}/bin/nc -x 192.0.2.30:1080 %h %p
      '') metadata.nodes
    )
  );
  fixture = "${pkgs.coreutils}/bin/env PYTHONPATH=${source} ${python}/bin/python3";
  testNetwork = {
    boot.loader.timeout = lib.mkForce 0;
    security.pki.certificateFiles = [ tls.ca.cert ];
    services.chrony.servers = lib.mkForce [ "nts.test.nix" ];
  };
  v4FixtureText = ''
    ${builtins.readFile inputs.cloudflare-ips-v4}
    192.0.2.32/28
  '';
  v6FixtureText = ''
    ${builtins.readFile inputs.cloudflare-ips-v6}
    2001:db8:1::32/128
  '';
  originInputs = inputs // {
    cloudflare-ips-v4 = pkgs.writeText "cloudflare-v4-fixture" v4FixtureText // {
      text = v4FixtureText;
    };
    cloudflare-ips-v6 = pkgs.writeText "cloudflare-v6-fixture" v6FixtureText // {
      text = v6FixtureText;
    };
  };
  bootstrap =
    lib.mapAttrs (_: system: system.extendModules { modules = [ testNetwork ]; })
      (import ../../nix/vps.nix { inherit inputs metadata; }).bootstrap;
  images = lib.mapAttrs (_: system: system.config.system.build.image) bootstrap;
  systems = lib.genAttrs [ "v1" "v2" ] (
    release:
    (inputs.colmena.lib.makeHive (
      (import ../../nix/vps.nix {
        inputs = originInputs;
        metadata = metadata // {
          nodes = lib.mapAttrs (
            name: node:
            node
            // {
              inherit release;
            }
          ) metadata.nodes;
        };
      }).hive
      // {
        defaults = { name, ... }: {
          imports = [
            testNetwork
            (import ./background.nix { scenario = "vps"; })
          ];
          environment.etc."vps-generation".text = release;
          systemd.network.networks."10-uplink".address = lib.optional (name == "west") "2001:db8:1::11/64";
          networking.firewall.allowedUDPPorts = lib.optional (name == "west") 443;
          systemd.services.application = lib.mkIf (name == "west") {
            wantedBy = [ "multi-user.target" ];
            serviceConfig.ExecStart = "${python}/bin/python3 -m http.server 18090 --bind 127.0.0.1 --directory ${pkgs.writeTextDir "index.html" "vps application"}";
          };
          systemd.services.http-origin-fixture = lib.mkIf (name == "west") {
            wantedBy = [ "multi-user.target" ];
            wants = [ "network-online.target" ];
            after = [ "network-online.target" ];
            serviceConfig.ExecStart = "${python}/bin/python3 ${../fixtures/vps_http_origin.py}";
          };
        };
      }
    )).toplevel
  );
  # These node modules describe QEMU hardware only. Guests boot the same raw
  # bootstrap images delivered to VPS, and are controlled over authenticated SSH.
  node = name: {
    virtualisation = {
      memorySize = 512;
      cores = 1;
      useBootLoader = true;
      useEFIBoot = name == "west";
      efi.keepVariables = false;
      directBoot.enable = false;
      installBootLoader = false;
      useDefaultFilesystems = false;
      diskImage = "./root.qcow2";
      mountHostNixStore = false;
      writableStore = false;
      sharedDirectories = lib.mkForce { };
      fileSystems = lib.mkForce {
        "/" = {
          device = "tmpfs";
          fsType = "tmpfs";
        };
      };
      # The test VLAN is the sole NIC, so the installed system sees eth0.
      qemu.networkingOptions = lib.mkForce [ ];
    };
  };
  # Colmena builds a profile link on the controller, then copies and activates
  # the prebuilt guest system. The guest store needs only runtime closures.
  hive = pkgs.writeText "vps-test-hive.nix" ''
    let
      inputs.nixpkgs-remote = { lib = import ${pkgs.path}/lib; legacyPackages.x86_64-linux = import ${pkgs.path} { system = "x86_64-linux"; }; };
      inputs.cloudflare-ips-v4 = ${originInputs.cloudflare-ips-v4};
      inputs.cloudflare-ips-v6 = ${originInputs.cloudflare-ips-v6};
      release = builtins.getEnv "VPS_RELEASE";
      metadata = builtins.fromJSON ${builtins.toJSON (builtins.toJSON metadata)};
      vps = import ${source}/nix/vps.nix {
        inherit inputs;
        directory = "/run/vps";
        metadata = metadata // { nodes = builtins.mapAttrs (name: node: node // {
          inherit release;
        }) metadata.nodes; };
      };
      systems = {
        ${lib.concatStringsSep "\n" (
          lib.mapAttrsToList (name: _: ''
            ${name} = {
              ${lib.concatMapStringsSep "\n"
                (
                  release:
                  let
                    system = systems.${release}.${name};
                  in
                  ''
                    ${release} = builtins.derivation {
                      name = "${system.name}";
                      system = "x86_64-linux";
                      builder = builtins.storePath "${pkgs.runtimeShell}";
                      # The explicit exit keeps the shell's log descriptors open while ln exits.
                      args = [
                        "-c"
                        "\"$1\" -s -- \"$2\" \"$out\"; exit $?"
                        "ln"
                        (builtins.storePath "${pkgs.coreutils}" + "/bin/ln")
                        (builtins.storePath "${system}")
                      ];
                    };
                  ''
                )
                [
                  "v1"
                  "v2"
                ]
              }
            };
          '') metadata.nodes
        )}
      };
    in vps.hive // {
      defaults = { lib, name, ... }: {
        options.system.build.toplevel = lib.mkOption {
          apply = _: systems.''${name}.''${release};
        };
      };
    }
  '';
  socks = pkgs.writeText "vps-upstream-socks.json" (
    builtins.toJSON {
      inbounds = [
        {
          type = "socks";
          listen = "192.0.2.30";
          listen_port = 1080;
        }
      ];
      outbounds = [
        {
          type = "direct";
          inet4_bind_address = "198.51.100.30";
        }
      ];
    }
  );
in
{
  name = "vps-deployment-and-exits";
  globalTimeout = 1800;
  qemu.forceAccel = true;
  defaults.networking.useDHCP = false;
  nodes = {
    edge = node "edge";
    west = node "west";
    controller = {
      services.dnsmasq = {
        enable = true;
        settings = {
          interface = "eth1";
          bind-interfaces = true;
          no-resolv = true;
          host-record = "docker.fixture.example,198.51.100.30";
          dhcp-range = "192.0.2.0,static,255.255.255.0";
          dhcp-host = "${
            (import (pkgs.path + "/nixos/lib/qemu-common.nix") { inherit (pkgs) lib stdenv; }).qemuNicMac 1
              nodes.west.virtualisation.test.nodeNumber
          },192.0.2.11";
          dhcp-option = [
            "option:router,192.0.2.30"
            "option:dns-server,192.0.2.30"
          ];
        };
      };
      virtualisation.memorySize = 2048;
      virtualisation.cores = 2;
      virtualisation.additionalPaths = [
        pkgs.path
        credentials
        hive
        dockerImage
      ];
      nix.settings = {
        experimental-features = [
          "nix-command"
          "flakes"
        ];
        substituters = lib.mkForce [ ];
        max-jobs = 1;
      };
      networking.firewall.enable = false;
      # sing-box schedules health probes while the default interface is online.
      networking.defaultGateway = "192.0.2.10";
      networking.interfaces.eth1.ipv4.addresses = lib.mkForce [
        {
          address = "192.0.2.30";
          prefixLength = 24;
        }
        {
          address = "198.51.100.30";
          prefixLength = 32;
        }
        {
          address = "192.0.2.31";
          prefixLength = 24;
        }
        {
          address = "192.0.2.32";
          prefixLength = 24;
        }
      ];
      networking.interfaces.eth1.ipv6.addresses = [
        {
          address = "2001:db8:1::30";
          prefixLength = 64;
        }
        {
          address = "2001:db8:1::32";
          prefixLength = 64;
        }
      ];
      environment.systemPackages = [
        python
        pkgs.gitMinimal
        (import ../../nix/wrangler.nix { inherit pkgs; })
        pkgs.curl
        pkgs.jq
        pkgs.nftables
        pkgs.openssl
        inputs.nixpkgs.legacyPackages.x86_64-linux.sing-box
        pkgs.wireguard-tools
        inputs.colmena.packages.x86_64-linux.default
      ];
      users.users.publisher.isNormalUser = true;
      services.chrony = {
        enable = true;
        enableNTS = true;
        servers = lib.mkForce [ ];
        extraConfig = ''
          local stratum 1
          allow 192.0.2.0/24
          ntsservercert ${cert}
          ntsserverkey ${key}
        '';
      };
      systemd.services.vps-dns-0 = {
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        serviceConfig.ExecStart = "${fixture} -m tests.fixtures.vps_dns 0 ${cert} ${key}";
      };
      systemd.services.vps-dns-1 = {
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        serviceConfig.ExecStart = "${fixture} -m tests.fixtures.vps_dns 1 ${cert} ${key}";
      };
      systemd.services.certificate-fixture = {
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        serviceConfig.ExecStart = "${python}/bin/python3 ${../fixtures/vps_certificate.py} ${cert} ${key}";
      };
      systemd.services.origin = {
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        serviceConfig.ExecStart = "${fixture} -m tests.fixtures.vm_network_fixture host";
      };
      systemd.services.socks = {
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        serviceConfig.ExecStart = "${pkgs.sing-box}/bin/sing-box run -c ${socks}";
      };
      systemd.services.wg-fixture = {
        wantedBy = [ "multi-user.target" ];
        after = [ "network.target" ];
        path = [
          pkgs.iproute2
          pkgs.wireguard-tools
        ];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        script = ''
          ip link add wg-fixture type wireguard
          ip address add 10.88.0.1/24 dev wg-fixture
          wg set wg-fixture private-key ${keys}/wg-server listen-port 51820 peer "$(cat ${keys}/wg-client.pub)" allowed-ips 10.88.0.2/32
          ip link set wg-fixture up
        '';
      };
      services.openvpn.servers.fixture.config = ''
        dev tun
        proto tcp-server
        port 1194
        server 10.89.0.0 255.255.255.0
        topology subnet
        ca ${tls.ca.cert}
        cert ${cert}
        key ${key}
        dh none
        verify-client-cert none
        username-as-common-name
        auth-user-pass-verify ${pkgs.writeShellScript "fixture-auth" ''test "$username:$password" = fixture:fixture''} via-env
        script-security 3
        data-ciphers AES-256-GCM:AES-128-GCM
        keepalive 10 60
      '';
    };
  };
  testScript = ''
    import runpy
    runtime = runpy.run_path("${inputs.infra.lib.testing.runtimePy}")
    with runtime["scenario"]([controller, edge, west], lambda: [
        (controller, "stream", "systemctl status vps-client vps-stream --no-pager; cat /run/stream-request /run/stream-response; journalctl -b -u vps-stream -u vps-client -n 100 --no-pager"),
        (controller, "edge", "ssh -n -o BatchMode=yes -o ConnectTimeout=3 ${metadata.nodes.edge.sshHost} 'systemctl --failed --no-pager; journalctl -b -u site-vps-proxy -n 100 --no-pager'"),
        (controller, "docker", "ssh -n -o BatchMode=yes -o ConnectTimeout=3 ${metadata.nodes.edge.sshHost} 'docker ps -a; docker network ls; nft list ruleset; journalctl -b -u docker --no-pager -n 80'"),
        (controller, "west", "ssh -n -o BatchMode=yes -o ConnectTimeout=3 ${metadata.nodes.west.sshHost} 'systemctl --failed --no-pager; journalctl -b -u site-vps-proxy -n 100 --no-pager'"),
    ]):
        import datetime
        import json
        from pathlib import Path
        import re
        import shlex
        import subprocess
        import textwrap

        controller.start()
        controller.wait_for_unit("dnsmasq.service")
        controller.wait_for_open_port(853, addr="192.0.2.30", timeout=30)
        controller.wait_for_open_port(4460, addr="192.0.2.30", timeout=30)
        controller.wait_for_open_port(1080, addr="192.0.2.30", timeout=30)
        controller.succeed("mkdir -m 700 -p /root/.ssh /run/vps; cp -r ${credentials}/. /run/vps/; chmod -R u+w /run/vps; install -m 600 ${keys}/ssh /root/.ssh/vps-deploy; install -m 600 ${sshConfig} /root/.ssh/config")
        addresses = {"edge": "192.0.2.10", "west": "192.0.2.11"}
        ssh_hosts = ${builtins.toJSON (lib.mapAttrs (_: node: node.sshHost) metadata.nodes)}
        ssh_ports = ${builtins.toJSON (lib.mapAttrs (_: node: node.sshServer.port) metadata.nodes)}
        images = ${builtins.toJSON (lib.mapAttrs (_: image: "${image}/nixos.img") images)}

        def remote(machine, command):
            return f"ssh -n -o BatchMode=yes -o ConnectTimeout=3 {ssh_hosts[machine.name]} " + shlex.quote("set -euo pipefail; " + command)

        def succeed(machine, command, timeout=60):
            return controller.succeed(remote(machine, command), timeout=timeout)

        def wait_unit(machine, unit):
            controller.wait_until_succeeds(remote(machine, "systemctl is-active " + unit), timeout=120)

        def poweroff(machine):
            # Return the SSH acknowledgement before shutdown closes its connection.
            succeed(machine, "systemd-run --unit=vps-test-poweroff --on-active=2s --timer-property=AccuracySec=100ms systemctl poweroff")
            machine.wait_for_shutdown(timeout=datetime.timedelta(seconds=60))

        def powercycle(machine):
            poweroff(machine)
            machine.start()
            wait_unit(machine, "sshd.service")

        with subtest("BIOS and UEFI bootstrap images start at 512 MiB with a grown root and disk swap"):
            for machine in (edge, west):
                image = images[machine.name]
                print(f"{machine.name}: raw image {Path(image).stat().st_size} bytes")
                subprocess.run(["${pkgs.qemu_test}/bin/qemu-img", "create", "-f", "qcow2", "-F", "raw", "-b", image,
                                str(machine.state_dir / "root.qcow2"), "10G"], check=True)
                machine.start()
            for machine in (edge, west):
                address = addresses[machine.name]
                scan = f"ssh-keyscan -p {ssh_ports[machine.name]} -t ed25519 {address} > /root/.ssh/{machine.name}.pub"
                controller.wait_until_succeeds(scan, timeout=120)
                fingerprint = controller.succeed(f"ssh-keygen -lf /root/.ssh/{machine.name}.pub").split()[1]
                machine.wait_for_console_text(re.escape(fingerprint), timeout=30)
                controller.succeed(f"cat /root/.ssh/{machine.name}.pub >> /root/.ssh/known_hosts")
                wait_unit(machine, "multi-user.target")
                succeed(machine, "swapon --show --noheadings | grep /var/lib/swapfile")
                root_bytes = int(succeed(machine, "df --output=size -B1 / | tail -n 1"))
                assert root_bytes > 9 * 1024**3, (machine.name, root_bytes)
                print(succeed(machine, "free -m; lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS; df -h / /boot; ip -4 address show eth0"))
        with subtest("System DNS uses cached DoT and time is authenticated with NTS"):
            for machine in (edge, west):
                succeed(
                    machine,
                    "chronyc -n waitsync 300 0 0 0.2"
                    " && chronyc -n ntpdata 192.0.2.30 | grep -Eq '^Authenticated *: Yes$'"
                    " && chronyc -n sources | grep -Eq '^\\^\\* 192\\.0\\.2\\.30\\b'"
                    " && chronyc makestep 0.1 0"
                    " && resolvectl flush-caches"
                    " && resolvectl reset-statistics",
                    timeout=90,
                )
                print(succeed(machine, "chronyc -n sources; chronyc -n authdata; resolvectl status"))
                succeed(machine, "getent ahostsv4 cached-" + machine.name + ".fixture.example")
                count = controller.succeed("cat /run/vps-dns-*.jsonl | grep -c cached-" + machine.name)
                succeed(machine, "getent ahostsv4 cached-" + machine.name + ".fixture.example")
                repeated = controller.succeed("cat /run/vps-dns-*.jsonl | grep -c cached-" + machine.name)
                stats = succeed(machine, "resolvectl statistics")
                hits = [int(line.split(":", 1)[1]) for line in stats.splitlines() if "Cache Hits:" in line]
                assert repeated == count and hits and hits[0] >= 1, (
                    repeated,
                    count,
                    controller.succeed("cat /run/vps-dns-*.jsonl"),
                    stats,
                    succeed(machine, "resolvectl show-cache"),
                )
            controller.succeed("systemctl stop vps-dns-0.service")
            for machine in (edge, west):
                controller.wait_until_succeeds(remote(machine, "getent ahostsv4 dot-failover.fixture.example"), timeout=45)
            controller.succeed("grep dot-failover /run/vps-dns-1.jsonl; systemctl start vps-dns-0.service")
        with subtest("Wrangler bundles both Workers with isolated files and persistent account state"):
            controller.succeed("test -s /run/vps/v1/workers/subscriptions/wrangler.json && test -s /run/vps/v1/secrets/certificates.json")
            controller.succeed("runuser -u publisher -- ${python}/bin/python3 ${source}/tests/integration/wrangler.py", timeout=120)
        def deploy(release, goal, target="edge,west"):
            status, output = controller.execute(
                f"VPS_RELEASE={release} colmena -f ${hive} apply {goal} --on {target} --eval-node-limit 1 --parallel 2 --no-substitute < /dev/null",
                timeout=300,
            )
            if status:
                try:
                    print(controller.execute("free -m; df -h / /nix/store; journalctl -b -u nix-daemon -u systemd-oomd --no-pager; dmesg | tail -n 40", timeout=10)[1])
                except Exception as error:
                    print("Controller deployment diagnostics:", error)
                for node_name in target.split(","):
                    try:
                        print(controller.execute(remote({"edge": edge, "west": west}[node_name], "journalctl -b -u site-vps-proxy -u site-vps-certificate -u nginx --no-pager -n 80"), timeout=10)[1])
                    except Exception as error:
                        print(f"Deployment diagnostics ({node_name}):", error)
                raise RuntimeError(f"{target}: Colmena {goal} exited {status}: {output}")
        with subtest("Colmena deploys through SSH aliases, identities, ports and a SOCKS proxy"):
            deploy("v1", "switch")
        for machine in (edge, west):
            wait_unit(machine, "site-vps-proxy.service")
            succeed(machine, "test $(stat -c %a /var/lib/site-vps/releases/v1/proxy.json) = 600")

        def docker_connectivity():
            controller.wait_until_succeeds(
                "test \"$(curl --fail --silent --show-error --max-time 5 http://192.0.2.10:18081/)\" = 'vps container'",
                timeout=60,
            )
            for network in ("bridge", "vps-fixture"):
                address = succeed(edge, f"docker run --rm --network {network} vps-network:test wget -T 5 -qO- http://docker.fixture.example:18080/")
                assert address.strip() == "192.0.2.10", (network, address)
            body = succeed(edge, "docker run --rm --network vps-fixture vps-network:test wget -T 5 -qO- http://fixture-web:8080/")
            assert body.strip() == "vps container", body

        with subtest("Docker bridges resolve DNS, reach external services and publish container ports"):
            wait_unit(edge, "docker.service")
            controller.succeed("ssh -o BatchMode=yes ${metadata.nodes.edge.sshHost} docker load < ${dockerImage}", timeout=120)
            succeed(edge, "docker network create vps-fixture")
            succeed(edge, "docker run -d --restart=always --name fixture-web --network vps-fixture -p 18081:8080 vps-network:test")
            docker_connectivity()
        with subtest("Docker connectivity survives daemon restart and firewall reload"):
            succeed(edge, "systemctl restart docker.service")
            docker_connectivity()
            succeed(edge, "systemctl reload nftables.service")
            docker_connectivity()

        providers = {
            mode: json.loads(
                controller.succeed(
                    "cat /run/vps/v1/subscriptions/primary/" + (mode + "/" if mode != "hy2" else "") + "linux.json"
                )
            )
            for mode in ("hy2", "trojan", "trojan-chain")
        }
        wait_unit(west, "nginx.service")

        def origin_request(release, suffix="", source="192.0.2.32", target="192.0.2.11", body=None):
            address = f"[{target}]" if ":" in target else target
            command = ["curl", "--fail", "--silent", "--show-error", "--noproxy", "*", "--max-time", "5",
                       "--interface", source, "-H", "Host: app.example:80", "-H", "CF-Connecting-IP: 203.0.113.77",
                       "-H", "X-Forwarded-For: 203.0.113.99", "-H", "X-Forwarded-Proto: https"]
            if body is not None:
                command.extend(["--data-binary", body])
            command.append(f"http://{address}/fixture-origin-{release}{suffix}")
            return json.loads(controller.succeed(shlex.join(command)))

        def wait_origin(release):
            controller.wait_until_succeeds(
                f"curl --fail --silent --max-time 5 --interface 192.0.2.32 http://192.0.2.11/fixture-origin-{release}",
                timeout=60,
            )

        with subtest("Colmena supplies the origin prefix and HTTP forwarding preserves application requests"):
            wait_unit(west, "http-origin-fixture.service")
            wait_origin("v1")
            assert origin_request("v1")["path"] == "/fixture-origin-v1"
            assert origin_request("v1", "/")["path"] == "/fixture-origin-v1/"
            response = origin_request("v1", "/items?q=one%20two", body="fixture body")
            assert (response["method"], response["path"], response["body"]) == ("POST", "/fixture-origin-v1/items?q=one%20two", "fixture body"), response
            assert response["headers"]["Host"] == "app.example:80", response
            for header in ("X-Real-IP", "X-Forwarded-For"):
                assert response["headers"][header] == "203.0.113.77", response
            assert response["headers"]["X-Forwarded-Proto"] == "https", response
            assert origin_request("v1", source="2001:db8:1::32", target="2001:db8:1::11")["path"] == "/fixture-origin-v1"
            assert json.loads(succeed(west, "curl --fail --silent http://127.0.0.1/fixture-origin-v1"))["path"] == "/fixture-origin-v1"
            assert controller.succeed("curl --silent --max-time 5 --interface 192.0.2.32 -o /dev/null -w '%{http_code}' http://192.0.2.11/") == "404"
            websocket = """
        import socket
        with socket.create_connection(('192.0.2.11', 80), timeout=5, source_address=('192.0.2.32', 0)) as connection:
            connection.sendall(b'GET /fixture-origin-v1/socket HTTP/1.1\\r\\nHost: app.example\\r\\nUpgrade: websocket\\r\\nConnection: Upgrade\\r\\nSec-WebSocket-Version: 13\\r\\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\\r\\n\\r\\n')
            reader = connection.makefile('rb')
            assert b'101' in reader.readline()
            while True:
                line = reader.readline()
                assert line, 'WebSocket upgrade closed before headers completed'
                if line == b'\\r\\n':
                    break
            payload, mask = b'websocket echo', b'1234'
            connection.sendall(bytes([0x81, 0x80 | len(payload)]) + mask + bytes(v ^ mask[i % 4] for i, v in enumerate(payload)))
            assert reader.read(2) == bytes([0x81, len(payload)])
            assert reader.read(len(payload)) == payload
        """
            controller.succeed("python3 -c " + shlex.quote(textwrap.dedent(websocket)))

        with subtest("Cloudflare source restrictions cover IPv4 and IPv6 TCP and UDP"):
            probe_cases = [
                (source, target, protocol, port, expected)
                for target, regular, cloudflare in (("192.0.2.11", "192.0.2.30", "192.0.2.32"),
                                                    ("2001:db8:1::11", "2001:db8:1::30", "2001:db8:1::32"))
                for source, allowed in ((regular, True), (cloudflare, False))
                for protocol, port, expected in (("tcp", 80, not allowed), ("tcp", 443, allowed), ("udp", 443, allowed))
            ]
            probe_batch = """
        import json, socket, sys
        from concurrent.futures import ThreadPoolExecutor

        cases = json.loads(sys.argv[1])

        def check_one(item):
            source, target, protocol, port, allowed = item
            family = socket.AF_INET6 if ':' in target else socket.AF_INET
            with socket.socket(family, socket.SOCK_STREAM if protocol == 'tcp' else socket.SOCK_DGRAM) as connection:
                connection.settimeout(3)
                connection.bind((source, 0))
                try:
                    connection.connect((target, int(port)))
                    if protocol == 'udp':
                        connection.send(b'port probe')
                        assert connection.recv(100) == b'port probe'
                except TimeoutError:
                    assert not allowed, item
                else:
                    assert allowed, item

        with ThreadPoolExecutor(max_workers=len(cases)) as pool:
            for future in [pool.submit(check_one, item) for item in cases]:
                future.result()
        """
            controller.succeed(shlex.join(["python3", "-c", textwrap.dedent(probe_batch), json.dumps(probe_cases)]), timeout=30)

        def request(path, expected, domain="origin.fixture.example", front=None, *, retries=5):
            node = path | {"tls": path["tls"] | {"certificate_path": "${tls.ca.cert}"}}
            config = {"inbounds": [{"type": "socks", "listen": "127.0.0.1", "listen_port": 11080}],
                      "outbounds": [node, front] if front else [node]}
            controller.succeed("printf %s " + shlex.quote(json.dumps(config)) + " > /run/client.json")
            controller.succeed("systemctl stop vps-client.service || true; systemd-run --unit=vps-client --collect sing-box run -c /run/client.json")
            controller.wait_for_open_port(11080)
            result = controller.succeed(f"curl --retry {retries} --retry-all-errors --retry-delay 1 --max-time 10 --fail -sS --socks5-hostname 127.0.0.1:11080 http://" + domain + ":18080/").strip()
            assert result == expected, (path["tag"], result, expected)

        def check_west_tls(certificate):
            fingerprint = "openssl x509 -noout -sha256 -fingerprint"
            expected = controller.succeed(f"{fingerprint} -in {certificate}").strip()
            for source, target in (("192.0.2.30", "192.0.2.11"), ("[2001:db8:1::30]", "[2001:db8:1::11]")):
                body = controller.succeed(
                    f"curl --fail -sS --max-time 10 --cacert ${tls.ca.cert} --interface {source.strip('[]')} "
                    f"--resolve 'app.test.nix:443:{target}' https://app.test.nix"
                )
                assert body.strip() == "vps application", (target, body)
                for name in ("app.test.nix", "west.test.nix"):
                    actual = controller.succeed(
                        f"set -o pipefail; timeout 10 openssl s_client -bind '{source}:0' -connect '{target}:443' "
                        f"-servername {name} -verify_hostname {name} -verify_return_error -CAfile ${tls.ca.cert} "
                        f"</dev/null 2>/dev/null | {fingerprint}"
                    ).strip()
                    assert actual == expected, (target, name, actual, expected)
            return expected

        def refresh_with_stopped_unit(unit):
            succeed(west, f'systemctl stop {unit}; test "$(systemctl show -P ActiveState {unit})" = inactive')
            succeed(west, "systemctl start site-vps-certificate.service", timeout=150)
            ready = (
                "test ! -e /var/lib/site-vps-certificate/fixture/changed && "
                "systemctl is-active --quiet site-vps-proxy.service && systemctl is-active --quiet nginx.service && "
                'test "$(systemctl show -P ActiveState site-vps-certificate-reload.service)" = inactive'
            )
            controller.wait_until_succeeds(remote(west, ready), timeout=120)

        with subtest("A new certificate reaches both TLS backends and restores inactive Nginx"):
            initial = check_west_tls("${cert}")
            controller.succeed(
                "umask 077; openssl req -quiet -newkey rsa:2048 -noenc -subj '/CN=*.test.nix' "
                "-addext 'subjectAltName=DNS:*.test.nix' -addext 'basicConstraints=critical,CA:FALSE' "
                "-CA ${tls.ca.cert} -CAkey ${tls.ca.key} -days 30 -keyout /run/leaf.key -out /run/leaf.crt && "
                "jq -n --rawfile certificate /run/leaf.crt --rawfile key /run/leaf.key "
                "'{certificate: $certificate, key: $key}' > /run/certificate-override.tmp && "
                "mv /run/certificate-override.tmp /run/certificate-override.json"
            )
            refresh_with_stopped_unit("nginx.service")
            rotated = check_west_tls("/run/leaf.crt")
            assert rotated != initial, rotated
            west_path = next(p for p in providers["trojan"]["outbounds"] if p["tag"] == "west · native · Trojan")
            request(west_path, addresses["west"])

        with subtest("An unchanged certificate restores the inactive proxy"):
            refresh_with_stopped_unit("site-vps-proxy.service")
            request(west_path, addresses["west"])

        with subtest("Each entry reaches native and userspace exits through both protocols"):
            expected = {"edge-native": "192.0.2.10", "west-native": "192.0.2.11", "us": "198.51.100.30", "west-wg": "10.88.0.2", "west-openvpn": "10.89.0.2"}
            matrix = []
            for entry in ("edge", "west"):
                for exit_id, address in expected.items():
                    carriers = ["edge", "west"] if exit_id == "us" else ["edge" if exit_id == "edge-native" else "west"]
                    for carrier in carriers:
                        for mode in ("hy2", "trojan"):
                            provider = providers[mode]
                            paths = provider["exits"][exit_id]["paths"]
                            path = next(p for p in provider["outbounds"] if p["tag"] in paths
                                        and p["server"] == addresses[entry]
                                        and p["tls"]["server_name"] == f"{carrier}.test.nix")
                            matrix.append((path, address))
            matrix_config = {
                "inbounds": [
                    {"type": "socks", "tag": f"in-{idx}", "listen": "127.0.0.1", "listen_port": 12000 + idx}
                    for idx in range(len(matrix))
                ],
                "outbounds": [
                    path | {"tag": f"out-{idx}", "tls": path["tls"] | {"certificate_path": "${tls.ca.cert}"}}
                    for idx, (path, _) in enumerate(matrix)
                ],
                "route": {
                    "rules": [
                        {"inbound": f"in-{idx}", "action": "route", "outbound": f"out-{idx}"}
                        for idx in range(len(matrix))
                    ]
                },
            }
            controller.succeed("printf %s " + shlex.quote(json.dumps(matrix_config)) + " > /run/matrix.json")
            controller.succeed("systemctl stop vps-matrix.service || true; systemd-run --unit=vps-matrix --collect sing-box run -c /run/matrix.json")
            try:
                controller.wait_for_open_port(12000)
                controller.wait_for_open_port(12000 + len(matrix) - 1)
                matrix_runner = """
        import json, subprocess, sys
        from concurrent.futures import ThreadPoolExecutor

        checks = json.loads(sys.argv[1])

        def verify_one(item):
            port, tag, expected_addr = item
            out = subprocess.check_output([
                'curl', '--retry', '5', '--retry-all-errors', '--retry-delay', '1',
                '--max-time', '10', '--fail', '-sS',
                '--socks5-hostname', f'127.0.0.1:{port}',
                'http://origin.fixture.example:18080/',
            ], text=True).strip()
            assert out == expected_addr, (tag, out, expected_addr)

        with ThreadPoolExecutor(max_workers=4) as pool:
            for future in [pool.submit(verify_one, item) for item in checks]:
                future.result()
        """
                matrix_checks = [(12000 + idx, path["tag"], address) for idx, (path, address) in enumerate(matrix)]
                controller.succeed(shlex.join(["python3", "-c", textwrap.dedent(matrix_runner), json.dumps(matrix_checks)]), timeout=180)
            finally:
                controller.execute("systemctl stop vps-matrix.service", timeout=30)
        with subtest("Local CHAIN dials the Trojan entry and the carrier supplies the exit"):
            front = {"inbounds": [{"type": "socks", "tag": "front", "listen": "127.0.0.1", "listen_port": 11081}],
                     "outbounds": [{"type": "direct", "tag": "direct"}]}
            controller.succeed("printf %s " + shlex.quote(json.dumps(front)) + " > /run/chain.json")
            controller.succeed("systemd-run --unit=vps-front sing-box run -c /run/chain.json")
            controller.wait_for_open_port(11081)
            path = next(p for p in providers["trojan-chain"]["outbounds"] if p["tag"] == "edge → west · native · Trojan via CHAIN")
            request(path, addresses["west"], front={"type": "socks", "tag": "CHAIN", "server": "127.0.0.1", "server_port": 11081})
            controller.wait_until_succeeds("journalctl -b -u vps-front --no-pager | grep -F '192.0.2.10:443'", timeout=10)
            controller.succeed("systemctl stop vps-front")
        with subtest("Exit DNS survives an unavailable resolver and a resolver returning SERVFAIL"):
            path = next(p for p in providers["trojan"]["outbounds"] if p["tag"] == "edge → west · [us] · Trojan")
            controller.succeed("systemctl stop vps-dns-0.service")
            request(path, "198.51.100.30", "transport.fixture.example")
            controller.succeed("systemctl start vps-dns-0.service")
            controller.wait_for_open_port(24443, addr="198.51.100.30", timeout=30)
            request(path, "198.51.100.30", "sf.fixture.example", retries=0)
            controller.wait_until_succeeds("grep -Fx '1 NOERROR' /run/vps-sf-replies", timeout=10)
            assert controller.succeed("cat /run/vps-sf-replies").splitlines() == ["0 SERVFAIL", "1 NOERROR"]
        with subtest("Path selection preserves healthy connections and survives carrier loss in auto mode"):
            controller.succeed("systemctl stop vps-client.service")
            controller.succeed("systemd-run --unit=vps-client --collect sing-box run -c /run/vps/failover.json")
            controller.wait_for_open_port(19090)

            def select_path(name):
                controller.succeed("curl --max-time 10 --fail -sS -X PUT -H 'Content-Type: application/json' --data " +
                                   shlex.quote(json.dumps({"name": name})) + " http://127.0.0.1:19090/proxies/proxy")
                selected = json.loads(controller.succeed("curl --max-time 10 --fail -sS http://127.0.0.1:19090/proxies/proxy"))
                assert selected["now"] == name, selected

            select_path("west · [us] · Trojan")
            stream = """
        import json, socket, time
        from pathlib import Path
        from tests.fixtures.network_fixture import read_exact
        with socket.create_connection(('127.0.0.1', 11080), timeout=3) as connection:
            connection.sendall(bytes.fromhex('050100'))
            assert read_exact(connection, 2) == bytes.fromhex('0500')
            connection.sendall(bytes.fromhex('05010001c633641e46a2'))
            assert read_exact(connection, 4) == bytes.fromhex('05000001')
            read_exact(connection, 6)
            connection.settimeout(30)
            with connection.makefile('rb') as reader:
                while True:
                    request = Path('/run/stream-request').read_text()
                    connection.sendall((request + '\\n').encode())
                    assert reader.readline(100).strip() == b'198.51.100.30'
                    Path('/run/stream-next').write_text(request)
                    Path('/run/stream-next').replace('/run/stream-response')
                    time.sleep(0.1)
        """
            controller.succeed("printf %s " + shlex.quote(textwrap.dedent(stream)) + " > /run/stream.py")
            controller.succeed("printf before-selection > /run/stream-request")
            controller.succeed("systemd-run --unit=vps-stream --collect ${fixture} /run/stream.py")
            controller.wait_until_succeeds("grep -Fx before-selection /run/stream-response")
            select_path("edge · [us] · Trojan")
            controller.succeed("printf after-selection > /run/stream-request.pending; mv /run/stream-request.pending /run/stream-request")
            controller.wait_until_succeeds("systemctl is-active vps-stream && grep -Fx after-selection /run/stream-response")
            controller.succeed("systemctl stop vps-stream.service")
            select_path("west · [us] · Trojan")
            poweroff(west)
            controller.fail("curl --max-time 5 --fail -sS --socks5-hostname 127.0.0.1:11080 http://198.51.100.30:18080/")
            selected = json.loads(controller.succeed("curl --fail -sS http://127.0.0.1:19090/proxies/proxy"))
            assert selected["now"] == "west · [us] · Trojan", selected
            select_path("自动 · us")
            controller.wait_until_succeeds("test \"$(curl --max-time 5 --fail -sS --socks5-hostname 127.0.0.1:11080 http://198.51.100.30:18080/)\" = 198.51.100.30", timeout=45)
            west.start()
            wait_unit(west, "site-vps-proxy.service")
        with subtest("A failed certificate refresh retains the active pair"):
            previous = succeed(west, "readlink /var/lib/site-vps-certificate/fixture/current")
            controller.succeed("touch /run/certificate-unavailable")
            try:
                status, output = controller.execute(remote(west, "systemctl start site-vps-certificate.service"), timeout=150)
                assert status == 1, (status, output)
                state = succeed(west, "systemctl show site-vps-certificate.service -p Result -p ExecMainStatus")
                assert set(state.splitlines()) == {"Result=exit-code", "ExecMainStatus=1"}, state
                assert succeed(west, "readlink /var/lib/site-vps-certificate/fixture/current") == previous
            except Exception:
                try:
                    print(controller.execute(remote(west, "systemctl show site-vps-certificate.service; journalctl -b -u site-vps-certificate.service --no-pager -n 40"), timeout=10)[1])
                except Exception as error:
                    print("Certificate diagnostics:", error)
                raise
            controller.succeed("rm /run/certificate-unavailable", timeout=10)
        with subtest("Boot deployment preserves active credentials until reboot"):
            deploy("v2", "boot", "west")
            # A restart before reboot still uses the running generation's credential path.
            succeed(west, "systemctl restart nginx.service")
            wait_origin("v1")
            assert origin_request("v1")["path"] == "/fixture-origin-v1"
            powercycle(west)
            wait_unit(west, "nginx.service")
            wait_unit(west, "http-origin-fixture.service")
            wait_origin("v2")
            assert origin_request("v2")["path"] == "/fixture-origin-v2"
            deploy("v1", "switch", "west")
            wait_origin("v1")
            assert origin_request("v1")["path"] == "/fixture-origin-v1"
        with subtest("Test, switch, reboot and rollback retain the required credentials"):
            deploy("v2", "test", "west")
            wait_origin("v2")
            assert origin_request("v2")["path"] == "/fixture-origin-v2"
            wait_unit(west, "site-vps-proxy.service")
            assert succeed(west, "cat /etc/vps-generation") == "v2"
            assert succeed(west, "cat /nix/var/nix/profiles/system/etc/vps-generation") == "v1"
            next_provider = json.loads(controller.succeed("cat /run/vps/v2/subscriptions/primary/trojan/linux.json"))
            next_path = next(p for p in next_provider["outbounds"] if p["tag"] == "edge → west · native · Trojan")
            request(next_path, "192.0.2.11")
            deploy("v2", "switch", "west")
            powercycle(west)
            wait_unit(west, "site-vps-proxy.service")
            request(next_path, "192.0.2.11")
            succeed(west, "nix-env -p /nix/var/nix/profiles/system --rollback; /nix/var/nix/profiles/system/bin/switch-to-configuration switch")
            wait_unit(west, "site-vps-proxy.service")
            assert succeed(west, "cat /etc/vps-generation") == "v1"
            wait_origin("v1")
            assert origin_request("v1")["path"] == "/fixture-origin-v1"
            old_path = next(p for p in providers["trojan"]["outbounds"] if p["tag"] == "edge → west · native · Trojan")
            request(old_path, "192.0.2.11")
            succeed(west, "test -f /var/lib/site-vps/releases/v1/proxy.json; test -f /var/lib/site-vps/releases/v2/proxy.json")
        powercycle(edge)
        wait_unit(edge, "site-vps-proxy.service")
        docker_connectivity()
        for machine in (edge, west):
            print(succeed(machine, "df -h / /boot; swapon --show"))
            poweroff(machine)
  '';
}
