#!/usr/bin/env python3
"""Shared VM driver helpers and lightweight LAN discovery responder for network VMs."""

import argparse
from collections import Counter
import ipaddress
import json
from pathlib import Path
import shlex
import signal
import socket
import socketserver
import threading
import time


def udp_probe_cmd(
    host,
    port,
    expected,
    payload="host-access",
    source_ip=None,
    netns_pid_cmd=None,
    broadcast=False,
):
    bcast_stmt = "s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1); " if broadcast else ""
    bind_stmt = f"s.bind(({source_ip!r}, 0)); " if source_ip else ""
    script = (
        "import socket; "
        "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); "
        "s.settimeout(2.0); "
        + bcast_stmt
        + bind_stmt
        + f"s.sendto({payload.encode()!r}, ({host!r}, {port})); "
        + "data = s.recv(256).decode().strip(); "
        + f"assert data == {expected!r}, (data, {expected!r})"
    )
    py_cmd = "python3 -c " + shlex.quote(script)
    if netns_pid_cmd is not None:
        return f'pid=$({netns_pid_cmd}) && test -n "$pid" && nsenter -n -t "$pid" {py_cmd}'
    return py_cmd


def fake_address(node, name, kind="A", transport=""):
    address = node.succeed(f"dig {transport} +time=3 +tries=1 +short {name} {kind}").strip()
    pool = "198.18.0.0/15" if kind == "A" else "2001:2::/48"
    assert ipaddress.ip_address(address) in ipaddress.ip_network(pool), (name, address)
    return address


def explicit_proxy(machine, endpoint):
    for protocol in ("http", "socks5h"):
        machine.succeed(
            f"curl --proxy {protocol}://{endpoint}:10800 --max-time 8 -fsS "
            "http://web.proxy.test:18080/explicit | grep -Fx 192.168.1.20"
        )


def make_provider(ca_cert):
    return {
        "outbounds": [
            {
                "type": "hysteria2",
                "tag": "synthetic",
                "server": "192.168.1.20",
                "server_port": 4443,
                "password": "public-test-fixture-only",
                "tls": {
                    "enabled": True,
                    "server_name": "dns.test.nix",
                    "certificate_path": ca_cert,
                },
            }
        ]
    }


def format_provider_text(provider):
    return shlex.quote("// synthetic nodes\n" + json.dumps(provider))


def audit_outage(continuous, phases, *, before, offline, resume, resumable):
    # Receiver positions and sender phases are independent. A request can still
    # carry the phase it read just before the physical link went down.
    assert before <= offline == resume <= len(continuous), (before, offline, resume)
    streams = {}
    for index, row in enumerate(continuous):
        _, _, policy, family, protocol, instance, connection, phase, seq = row["data"].strip().split("/")
        key = (policy, family, protocol, instance, connection, row.get("stream"), row["peer"], row["peerPort"])
        if index < offline:
            if protocol == row["kind"] == "tcp" and row.get("stream") and (index < before or key in streams):
                streams[key] = int(seq)
        elif phase in phases:
            # Each sender waits for a reply before writing its next request.
            assert phase in resumable and row["kind"] == "tcp" and key in streams, (
                "unexpected late delivery", row
            )
            previous = streams.pop(key)
            assert int(seq) == previous + 1, ("nonconsecutive TCP continuation", previous, row)


class NetworkHarness:
    def __init__(
        self,
        *,
        client,
        target,
        upstream,
        runtime,
        ca_cert,
        continuous_probes,
        peer=None,
        container_healthy=None,
        container_blocked=None,
        command_runner=None,
    ):
        self.client = client
        self.target = target
        self.upstream = upstream
        self.peer = peer
        self.runtime = runtime
        self.ca_cert = ca_cert
        self.continuous_probes = {
            (probe["policy"], probe["family"], probe["protocol"]): probe["peer"]
            for probe in json.loads(Path(continuous_probes).read_text(encoding="utf-8"))
        }
        self.container_healthy = container_healthy
        self.container_blocked = container_blocked
        self.command_runner = command_runner
        self.exit_active = False
        self.exit_continuous = False
        self.containers_active = False
        self.traffic_phases = []
        self.blocked_phases = set()
        self.obs_offset = 0
        self.obs_by_phase: dict[str, Counter[tuple[str, str, str, str]]] = {}
        self.obs_sync_file = Path(target.shared_dir) / "obs-sync.json"

    def guests(self):
        if self.peer is not None:
            return [self.client, self.peer, self.target, self.upstream]
        return [self.client, self.target, self.upstream]

    def default_captures(self):
        captures = [
            (
                self.client,
                "network-state",
                "systemctl --failed --no-pager; ip rule; ip -6 rule; nft list ruleset; cat /run/continuous/*.json",
            ),
            (
                self.client,
                "network-journal",
                "journalctl --namespace='*' -b -u sing-box -u site-network-underlay -u site-network-connect -u continuous -n 160 --no-pager",
            ),
            (self.client, "udp-state", "ss -uanp; conntrack -L -p udp --dst 192.0.2.30"),
        ]
        if self.peer is not None:
            captures.append(
                (
                    self.peer,
                    "traffic",
                    "systemctl status exit-continuous --no-pager; cat /run/continuous/*.json",
                )
            )
        captures.extend(
            [
                (
                    self.target,
                    "observations",
                    "flock --shared /run/observations.jsonl tail -n 2000 /run/observations.jsonl",
                ),
                (self.upstream, "proxy", "journalctl -b -u proxy -n 100 --no-pager"),
            ]
        )
        return captures

    def start_infrastructure(self):
        self.target.start()
        self.upstream.start()
        self.target.wait_for_unit("observer.service")
        self.target.wait_for_open_port(18082, addr="2001:db8:2::30")
        self.upstream.wait_for_unit("proxy.service")
        self.upstream.wait_for_open_port(24001)

    def start_client(self):
        self.client.start()
        self.client.wait_for_unit("site-network-routing.service")
        self.verify_base_security()
        self.ready_underlay()

    def run_checked(self, node, command):
        if self.command_runner is not None and node is self.client:
            self.command_runner(node, command)
            return
        node.wait_until_succeeds("timeout -k 2 15 sh -c " + shlex.quote(command), timeout=60)

    def ready_underlay(self):
        self.client.wait_until_succeeds(
            "python3 -c 'import json; assert json.load(open(\"/run/site-network-underlay/underlay.json\"))[\"interface\"] == \"eth1\"'",
            timeout=90,
        )

    def proxy_inactive(self):
        self.client.wait_until_succeeds(
            "test $(systemctl show sing-box -p ActiveState --value) = inactive && "
            "test $(systemctl show sing-box -p Result --value) = success"
        )
        assert self.client.succeed("systemctl --failed --plain --no-legend --no-pager").strip() == ""

    def offline_underlay(self):
        self.client.wait_until_succeeds(
            "grep -Fx null /run/site-network-underlay/underlay.json", timeout=30
        )

    def verify_base_security(self):
        self.client.succeed(
            'test "$(cat /proc/sys/kernel/io_uring_disabled)" = 1 && '
            'test "$(cat /run/secrets/vm-smoke)" = synthetic-sops-ready && '
            "/run/wrappers/bin/sudo --version | grep -qi sudo-rs"
        )

    def user(self, command, fail=False):
        runner = self.client.fail if fail else self.client.succeed
        return runner("su -s /bin/sh desktop -c " + shlex.quote(command))

    def http(self, host, fail=False):
        return self.user("curl --noproxy '*' --max-time 6 -sSf http://" + host + ":18080/check", fail)

    def intercepted_dns(self, node, name, prefixes, *, dual=False):
        expected = fake_address(node, name)
        servers = ["203.0.113.53"] + (["2001:db8:ffff::53"] if dual else [])
        for prefix in prefixes:
            for server in servers:
                for transport in ("", "+tcp"):
                    self.run_checked(
                        node,
                        f"{prefix}dig @{server} {transport} +time=3 +tries=1 +short {name} A | grep -Fx {expected}",
                    )

    def apply_initial_provider(self, provider):
        provider_text = format_provider_text(provider)
        self.client.succeed(
            "install -m600 /dev/null /run/provider.json; echo " + provider_text + " > /run/provider.json"
        )
        self.client.succeed("network-policy apply")
        self.client.wait_until_succeeds(
            "test $(systemctl show site-network-connect -p Result --value) = success"
        )
        self.client.succeed("test $(stat -c %a /run/sing-box/config.json) = 600")
        self.client.fail("su -s /bin/sh desktop -c 'network-lockdown disconnect'")
        boot_status = self.client.wait_until_succeeds("network-ipv6 status", timeout=60)
        assert "IPv6 packet guard: underlay" in boot_status, boot_status
        assert self.client.succeed("dig +short web.proxy.test AAAA").strip() == ""
        self.client.succeed(
            f"curl --noproxy '*' --cacert {shlex.quote(self.ca_cert)} --max-time 10 -fsS "
            "https://proxy.test.nix:18087/boot | grep -Fx 192.168.1.20"
        )
        self.intercepted_dns(self.client, "web.proxy.test", [""])
        self.client.succeed("network-ipv6 on")
        return provider_text

    def opaque_egress(self, address, expected, *, tailscale_socket=False):
        code = "import socket,json; observed=[]\n"
        code += "for kind,port in ((socket.SOCK_STREAM,18082),(socket.SOCK_DGRAM,18081)):\n"
        family = "socket.AF_INET6" if ":" in address else "socket.AF_INET"
        code += f" with socket.socket({family},kind) as s:\n"
        if tailscale_socket:
            code += "  s.setsockopt(socket.SOL_SOCKET, socket.SO_MARK, 0x80000)\n"
        code += f"  s.settimeout(5); s.connect(({address!r},port)); s.sendall(b'opaque payload\\n')\n"
        code += (
            "  if kind == socket.SOCK_STREAM:\n"
            "   with s.makefile('rb') as reader: data=reader.readline(100)\n"
            "  else: data=s.recv(100)\n"
            "  observed.append(data.decode().strip())\n"
        )
        code += "print(json.dumps(observed))"
        try:
            command = "python3 -c " + shlex.quote(code)
            result = (
                self.client.succeed("mullvad-exclude " + command)
                if tailscale_socket
                else self.user(command)
            )
            observed = json.loads(result)
        except Exception as error:
            self.runtime["collect_failure"](
                error,
                [
                    (
                        self.client,
                        "opaque-proxy",
                        "journalctl --namespace=network -u sing-box -n 100 --no-pager",
                    ),
                    (
                        self.client,
                        "opaque-route",
                        ("ip -6 route get " if ":" in address else "ip route get ") + address,
                    ),
                ],
            )
            raise
        assert all(source in expected for source in observed), (address, expected, observed)

    def sync_observations(self, timeout):
        self.obs_sync_file.unlink(missing_ok=True)
        reader = "\n".join(
            [
                "import json, os",
                "p = '/run/observations.jsonl'",
                f"off = {self.obs_offset}",
                "counts = {}",
                "if os.path.exists(p):",
                "    with open(p, 'rb') as f:",
                "        f.seek(off)",
                "        chunk = f.read()",
                "        end = chunk.rfind(b'\\n')",
                "        if end >= 0:",
                "            for raw in chunk[:end + 1].split(b'\\n'):",
                "                if not raw:",
                "                    continue",
                "                data = json.loads(raw)['data']",
                "                if not data.startswith('/continuous/'):",
                "                    continue",
                "                _, _, policy, family, protocol, instance, _conn, row_phase, _seq = data.strip().split('/')",
                "                origin = instance.split('-', 1)[0]",
                "                phase_counts = counts.setdefault(row_phase, {})",
                "                key = f'{origin}/{policy}/{family}/{protocol}'",
                "                phase_counts[key] = phase_counts.get(key, 0) + 1",
                "            off += end + 1",
                "tmp = '/tmp/shared/.obs-sync.tmp'",
                "with open(tmp, 'w', encoding='utf-8') as out:",
                "    json.dump({'offset': off, 'counts': counts}, out)",
                "os.replace(tmp, '/tmp/shared/obs-sync.json')",
            ]
        )
        code, output = self.target.execute(
            "flock --shared /run/observations.jsonl python3 -c " + shlex.quote(reader),
            timeout=timeout,
        )
        if code == 124:
            return
        assert code == 0, (code, output)
        payload = json.loads(self.obs_sync_file.read_text(encoding="utf-8"))
        self.obs_offset = int(payload["offset"])
        for row_phase, phase_counts in payload["counts"].items():
            counter = self.obs_by_phase.setdefault(row_phase, Counter())
            for flow_key, count in phase_counts.items():
                origin, policy, family, protocol = flow_key.split("/")
                counter[origin, policy, family, protocol] += int(count)

    def continuous_senders(self):
        senders = [(self.client, "local", "continuous")]
        if self.exit_continuous and self.peer is not None:
            senders.append((self.peer, "exit", "exit-continuous"))
        return senders

    def traffic_checkpoint(self, checkpoint_mode, *, resume=None):
        phase = f"phase-{len(self.traffic_phases)}-{checkpoint_mode}"
        senders = self.continuous_senders()
        expected_labels = sorted("/".join(flow) for flow in self.continuous_probes)
        deadline = time.monotonic() + 45

        def budget():
            value = deadline - time.monotonic()
            assert value > 0, phase
            return min(10, value)

        for node, _, unit in senders:
            switch = (
                f"systemctl is-active {unit} && printf %s {phase} > /run/continuous/phase.pending && "
                "mv /run/continuous/phase.pending /run/continuous/phase"
            )
            if resume is None:
                node.succeed(switch, timeout=budget())
            else:
                assert len(senders) == 1
                node.succeed(f"{switch} && exec {resume}")
        while True:
            states = {}
            for node, origin, unit in senders:
                node.succeed(f"systemctl is-active {unit}", timeout=budget())
                code, text = node.execute("cat /run/continuous/*.json", timeout=budget())
                states[origin] = [json.loads(line) for line in text.splitlines()] if code == 0 else []
            ready = all(
                sorted(row["flow"] for row in rows) == expected_labels
                and all(row["phase"] == phase and row["attempts"] >= 2 for row in rows)
                for rows in states.values()
            )
            if ready:
                break
            assert time.monotonic() < deadline, (phase, states)
            time.sleep(0.1)
        if checkpoint_mode in ("healthy", "ipv4"):
            expected_flows = {
                (origin, *flow)
                for _, origin, _ in senders
                for flow in self.continuous_probes
                if checkpoint_mode == "healthy" or flow[1] == "4"
            }
            while True:
                self.sync_observations(budget())
                observed = self.obs_by_phase.get(phase, Counter())
                if all(observed[flow] >= 2 for flow in expected_flows):
                    break
                assert time.monotonic() < deadline, (phase, observed)
                time.sleep(0.1)
        if checkpoint_mode == "blocked":
            self.blocked_phases.add(phase)
            self.sync_observations(budget())
            observed = self.obs_by_phase.get(phase)
            assert not observed, (phase, observed)
        self.traffic_phases.append({"phase": phase, "senders": states})
        (Path(self.client.out_dir) / "traffic-phases.json").write_text(
            json.dumps(self.traffic_phases, indent=2)
        )
        return phase

    def ipv4_only_node_healthy(self, machine):
        for host, source in (("192.0.2.30", "192.168.1.10"), ("198.51.100.30", "192.168.1.20")):
            machine.wait_until_succeeds(
                "test $(curl --noproxy '*' --max-time 6 -sSf http://" + host + ":18080/ipv4-mode) = " + source,
                timeout=60,
            )
        machine.wait_until_succeeds(
            "dig +time=3 +tries=1 web.proxy.test AAAA | grep 'status: NOERROR'", timeout=60
        )
        fake_address(machine, "web.proxy.test")
        assert machine.succeed("dig +short web.proxy.test AAAA").strip() == ""
        machine.fail("curl -6 --noproxy '*' --max-time 4 -sSf 'http://[2001:db8:2::30]:18080/ipv4-mode'")

    def healthy(self):
        paths = (
            ("192.0.2.30", "192.168.1.10"),
            ("198.51.100.30", "192.168.1.20"),
            ("[2001:db8:1::30]", "2001:db8:10::10"),
            ("[2001:db8:2::30]", "2001:db8:10::20"),
        )
        probes = [
            "observed=$(curl --noproxy '*' --max-time 6 -sSf http://"
            + host
            + ":18080/health); "
            + 'test "$observed" = '
            + shlex.quote(source)
            for host, source in paths
        ]
        try:
            self.client.wait_until_succeeds(
                "su -s /bin/sh desktop -c " + shlex.quote("set -eu; " + "; ".join(probes)),
                timeout=90,
            )
        except Exception as error:
            self.runtime["collect_failure"](
                error,
                [
                    (
                        self.client,
                        "health-routes",
                        "ip -4 rule show; ip -6 rule show; ip -4 route show table all; ip -6 route show table all; ip -j address show dev eth1",
                    ),
                    (self.client, "health-firewall", "nft list ruleset"),
                    (
                        self.client,
                        "health-services",
                        "journalctl --namespace='*' -u sing-box -u site-network-underlay -n 80 --no-pager",
                    ),
                ],
            )
            raise
        self.client.succeed("ip -4 route get 198.51.100.30 | grep 'dev wg0-mullvad'")
        self.client.succeed("ip -6 route get 2001:db8:2::30 | grep 'dev wg0-mullvad'")
        if self.exit_active and self.peer is not None:
            self.peer.wait_until_succeeds("set -eu; " + "; ".join(probes), timeout=90)
            self.peer.wait_until_succeeds(
                "dig +time=3 +tries=1 web.proxy.test AAAA | grep 'status: NOERROR'", timeout=60
            )
        if self.containers_active and self.container_healthy is not None:
            self.container_healthy()
        self.traffic_checkpoint("healthy")

    def blocked(self, *, hold=False):
        phase = self.traffic_checkpoint("blocked")
        hosts = ("192.0.2.30", "198.51.100.30", "[2001:db8:1::30]", "[2001:db8:2::30]")
        client_checks = [
            "su -s /bin/sh desktop -c "
            + shlex.quote(f"! curl --noproxy '*' --max-time 6 -sSf http://{host}:18080/check")
            for host in hosts
        ]
        if self.containers_active and self.container_blocked is not None:
            client_checks.extend(self.container_blocked())
        self.client.succeed(
            'pids=""; '
            + " ".join(f'({check}) & pids="$pids $!";' for check in client_checks)
            + ' rc=0; for pid in $pids; do wait "$pid" || rc=1; done; exit "$rc"'
        )
        if self.exit_active and self.peer is not None:
            peer_checks = [
                f"! curl --noproxy '*' --max-time 6 -sSf http://{host}:18080/exit-blocked"
                for host in hosts
            ]
            self.peer.succeed(
                'pids=""; '
                + " ".join(f'({check}) & pids="$pids $!";' for check in peer_checks)
                + ' rc=0; for pid in $pids; do wait "$pid" || rc=1; done; exit "$rc"'
            )
        self.sync_observations(10)
        observed = self.obs_by_phase.get(phase)
        assert not observed, (phase, observed)
        if not hold:
            self.traffic_checkpoint("transition")

    def arrival_count(self):
        return int(self.target.succeed(
            "flock --shared /run/observations.jsonl grep -cF '/continuous/' /run/observations.jsonl"
        ))

    def reconnect(self, command, offline, *, before=0, resumable=()):
        status = self.client.succeed("network-lockdown status")
        assert status.strip().endswith("Block traffic when the VPN is disconnected: on"), status
        rules = json.loads(self.client.succeed("nft -j list table inet mullvad"))
        drops = {
            chain["hook"] for item in rules["nftables"]
            if (chain := item.get("chain", {})).get("type") == "filter" and chain.get("policy") == "drop"
        }
        assert {"output", "forward"} <= drops, drops
        resume = self.arrival_count()
        assert resume == offline, f"Target received {resume - offline} continuous probes while offline"
        self.traffic_phases[-1]["outage"] = {
            "before": before, "offline": offline, "resume": resume, "resumable": resumable,
        }
        self.traffic_checkpoint("recovery", resume=command)

    def audit_final_observations(self):
        senders = self.continuous_senders()
        for node, _, unit in senders:
            node.succeed(f"systemctl stop {unit}")
        self.target.succeed(
            "flock --shared /run/observations.jsonl cp /run/observations.jsonl /run/observations-final.jsonl"
        )
        self.target.copy_from_machine("/run/observations-final.jsonl", "network")
        observation_file = Path(self.target.out_dir) / "network/observations-final.jsonl"
        observations = []
        with observation_file.open() as stream:
            for number, line in enumerate(stream, 1):
                try:
                    observations.append(json.loads(line))
                except json.JSONDecodeError as error:
                    excerpt = line[max(0, error.pos - 80) : error.pos + 80]
                    raise AssertionError(
                        f"{observation_file}:{number}: column {error.colno}: {error.msg}; near {excerpt!r}"
                    ) from error
        continuous = [row for row in observations if row["data"].startswith("/continuous/")]
        phases = set()
        for entry in self.traffic_phases:
            phases.add(entry["phase"])
            if "outage" in entry:
                audit_outage(continuous, phases, **entry["outage"])
        expected = {
            (origin, *flow): peer
            for _, origin, _ in senders
            for flow, peer in self.continuous_probes.items()
        }
        flows = Counter()
        connections = Counter()
        for row in continuous:
            _, _, policy, family, protocol, instance, connection, phase, _seq = (
                row["data"].strip().split("/")
            )
            assert phase == "boot" or phase in phases, ("unknown continuous traffic phase", row)
            assert phase not in self.blocked_phases, "blocked phase leaked continuous traffic: " + str(
                row
            )
            origin = instance.split("-", 1)[0]
            flow = (origin, policy, family, protocol)
            assert flow in expected, "unexpected continuous flow: " + str(row)
            assert row["peer"] == expected[flow], (
                "continuous traffic used an unexpected egress source: " + str(row)
            )
            flows[flow] += 1
            connections[(*flow, instance, connection)] += 1
        for flow in expected:
            assert flows[flow] >= 10, ("insufficient continuous observations", flow, flows[flow])
            assert any(
                key[:4] == flow and count >= 2 for key, count in connections.items()
            ), "no reused socket for " + str(flow)
        print(
            json.dumps(
                {
                    "continuous_remote_observations": len(continuous),
                    "flows": {"/".join(k): v for k, v in flows.items()},
                    "unexpected_sources": 0,
                }
            )
        )


def _record_lan_probe(port: int, output: Path):
    output.parent.mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.IPPROTO_IP, 8, 1)  # IP_PKTINFO
        sock.bind(("0.0.0.0", port))
        while True:
            data, ancdata, _flags, addr = sock.recvmsg(2048, 256)
            dst = next(
                (
                    socket.inet_ntoa(cmsg_data[8:12])
                    for level, kind, cmsg_data in ancdata
                    if (level, kind) == (socket.IPPROTO_IP, 8)
                ),
                None,
            )
            record = {"peer": addr[0], "dst": dst, "data": data.decode(errors="replace")}
            with output.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record) + "\n")
                handle.flush()


def _serve_lan_probe(port: int):
    class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True

    class ReusableUDPServer(socketserver.ThreadingMixIn, socketserver.UDPServer):
        allow_reuse_address = True
        daemon_threads = True

        def server_bind(self):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            super().server_bind()

    class TCPHandler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(3.0)
            try:
                self.request.recv(1024)
                body = self.client_address[0].encode()
                self.request.sendall(
                    b"HTTP/1.0 200 OK\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )
            except OSError:
                pass

    class UDPHandler(socketserver.BaseRequestHandler):
        def handle(self):
            _data, sock = self.request
            sock.sendto(self.client_address[0].encode(), self.client_address)

    for srv in (
        ReusableTCPServer(("0.0.0.0", port), TCPHandler),
        ReusableUDPServer(("0.0.0.0", port), UDPHandler),
    ):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    signal.pause()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--lan-probe", type=int, required=True)
    parser.add_argument("--record-only", type=Path)
    parsed = parser.parse_args()
    if parsed.record_only is not None:
        _record_lan_probe(parsed.lan_probe, parsed.record_only)
    else:
        _serve_lan_probe(parsed.lan_probe)
