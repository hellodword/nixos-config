#!/usr/bin/env python3
"""Shared VM driver helpers and lightweight LAN discovery responder for network VMs."""

import argparse
from collections import Counter
from datetime import timedelta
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
        + f"assert s.sendto({payload.encode()!r}, ({host!r}, {port})) == {len(payload.encode())}; "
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


def continuous_records(observations):
    for row in observations:
        data = row["data"]
        assert not data.startswith(("GET /blocked/", "/blocked/")), ("blocked probe delivered", row)
        if data.startswith("GET /daemon-loss "):
            assert row["peer"] == "192.168.1.20", ("unprotected request after daemon loss", row)
        if data.startswith("/continuous/"):
            window = row.get("window")
            assert isinstance(window, str) and window and window != "closed", ("delivery outside an open window", row)
            assert isinstance(row.get("ipv4_only"), bool), ("missing receiver permissions", row)
            yield row


ETH1_FIELDS = ("ifindex", "carrier", "carrier_changes", "tx_packets", "tx_bytes")


def verify_carrier_loss(start, end):
    assert all(type(sample.get(k)) is int and sample[k] >= 0
               for sample in (start, end) for k in ETH1_FIELDS), ("missing eth1 counters", start, end)
    assert start["ifindex"] > 0 and start["carrier"] == 0 and start == end, (
        "eth1 changed while unplugged", start, end
    )


def audit_observations(observations, checkpoints, expected):
    """Match each delivery to its sender lifetime and the receiver's open window."""
    continuous = list(continuous_records(observations))
    active = {}
    registered = {}
    windows = {}
    grants = {}
    outages = []
    outages_before_window = {}
    window = previous_mode = ipv6_grant = None
    for index, entry in enumerate(checkpoints):
        phase, mode = entry["phase"], entry["mode"]
        if mode == "recovery":
            assert index and "outage" in checkpoints[index - 1], ("missing outage evidence", entry)
        if mode in ("activate", "recovery"):
            window = phase
            outages_before_window[window] = len(outages)
        assert isinstance(entry.get("ipv4_only"), bool), ("missing sender permissions", entry)
        if mode in ("activate", "ipv4"):
            assert entry["ipv4_only"], ("expected IPv4-only phase", entry)
        if entry["ipv4_only"]:
            ipv6_grant = None
        elif ipv6_grant is None:
            assert mode == "ipv6-on", ("missing IPv6 enable request", entry)
            ipv6_grant = phase
        grants[phase] = ipv6_grant
        windows[phase] = None if mode == "blocked" else window
        for origin, states in entry["senders"].items():
            instances = {state["instance"] for state in states}
            assert len(instances) == 1, ("inconsistent probe instances", entry)
            instance = instances.pop()
            if origin in active:
                reboot = origin == "local" and previous_mode == "power-transition"
                assert (active[origin] != instance) == reboot, ("unexpected sender lifetime", entry)
            active[origin] = instance
            registered[phase, instance] = origin
        if "outage" in entry:
            outage = entry["outage"]
            recovery = checkpoints[index + 1]
            assert recovery["mode"] == "recovery", recovery
            assert 0 <= outage["before"] <= outage["offline"] <= outage["resume"] <= len(continuous), outage
            if checkpoints[index - 1]["mode"] == "carrier-loss":
                prior, loss = checkpoints[index - 2:index]
                assert prior["mode"] == "before-link-loss" and mode == "blocked", outage
                assert list(outage["resumable"]) == [prior["phase"], loss["phase"]], outage
                assert "eth1" in prior and "eth1" in outage, ("missing carrier evidence", prior, outage)
                verify_carrier_loss(prior["eth1"], outage["eth1"])
            else:
                assert "eth1" not in outage and outage["offline"] == outage["resume"], outage
            boundary = outage["before"] if outage["resumable"] else outage["offline"]
            assert not outages or outages[-1]["resume"] <= boundary, outage
            assert all(windows[p] == window for p in outage["resumable"]), outage
            outages.append(dict(outage, source=window, recovery=recovery["phase"]))
        previous_mode = mode

    flows, connections = Counter(), Counter()
    streams, pending = {}, {}
    last_tcp = {}
    delivered = set()
    completed = 0
    recovery_window = None
    for index, row in enumerate(continuous):
        # Observations are ordered by the receiver. Consecutive outages may
        # have no deliveries between them.
        while completed < len(outages) and index == outages[completed]["resume"]:
            outage = outages[completed]
            if not outage["resumable"] or outage["source"] != recovery_window:
                pending.clear()
            if outage["resumable"]:
                for key, (seen_in, first, last) in streams.items():
                    if seen_in == outage["source"] and first < outage["before"]:
                        pending[key] = (outage["resumable"], last + 1)
            streams.clear()
            recovery_window = outage["recovery"]
            completed += 1

        _, _, policy, family, protocol, instance, connection, phase, seq = row["data"].strip().split("/")
        assert (phase, instance) in registered, ("unregistered sender or phase", row)
        assert outages_before_window.get(row["window"]) == completed, ("unexpected receiver window", row)
        if family == "6":
            assert grants[phase] is not None and not row["ipv4_only"], (
                "IPv6 application traffic restricted at send or delivery",
                {"sender_ipv4_only": grants[phase] is None, "receiver_ipv4_only": row["ipv4_only"]}, row,
            )
            assert row.get("ipv6_grant") == grants[phase], ("missing or revoked IPv6 grant", grants[phase], row)
        flow = (registered[phase, instance], policy, family, protocol)
        assert row["kind"] == protocol and flow in expected, ("unexpected continuous flow", row)
        assert row["peer"] == expected[flow], ("unexpected egress source", row)
        grant = grants[phase] if family == "6" else None
        sender = (*flow, instance, connection)
        stream = row.get("stream")
        assert connection and row.get("peerPort"), ("missing connection identity", row)
        key = (sender, stream, row["peer"], row["peerPort"], grant)
        message = (flow, instance, int(seq))
        unplugged = False
        if completed < len(outages):
            upcoming = outages[completed]
            if "eth1" in upcoming and index >= upcoming["before"]:
                # A packet already on the network can arrive after carrier loss.
                assert row["window"] == upcoming["source"] and phase == upcoming["resumable"][0], (
                    "unexpected delivery while unplugged", row
                )
                assert message not in delivered, ("repeated delivery while unplugged", row)
                unplugged = index >= upcoming["offline"]
        delivered.add(message)
        if protocol == "tcp":
            assert stream, ("missing TCP stream", row)
            if unplugged:
                # Both endpoints identify a single connection. The sender
                # needs a reply over eth1 before it can issue another request.
                for endpoint in (sender, stream):
                    if endpoint in last_tcp:
                        prior, position, previous = last_tcp[endpoint]
                        assert prior == key, ("changed TCP identity", prior, row)
                        assert position < upcoming["offline"], ("second offline TCP delivery", row)
                        assert int(seq) == previous + 1, ("nonconsecutive offline TCP delivery", previous, row)
            last_tcp[sender] = last_tcp[stream] = key, index, int(seq)
        if windows[phase] != row["window"]:
            # A sender waits for a reply before writing its next message. A
            # continuation consumes the outstanding request and cannot renew it.
            assert row["window"] == recovery_window and key in pending, ("unexpected late delivery", row)
            permitted, next_seq = pending.pop(key)
            assert phase in permitted, ("unexpected continuation phase", permitted, row)
            assert int(seq) == next_seq, ("nonconsecutive TCP continuation", next_seq, row)
        elif protocol == "tcp":
            pending.pop(key, None)
            if unplugged:
                # The reply cannot reach the sender to authorize another write.
                streams.pop(key, None)
            else:
                first = streams[key][1] if key in streams else index
                streams[key] = (row["window"], first, int(seq))
        flows[flow] += 1
        connections[sender] += 1
    for flow in expected:
        assert flows[flow] >= 10, ("insufficient continuous observations", flow, flows[flow])
        assert any(
            key[:4] == flow and count >= 2 for key, count in connections.items()
        ), "no reused socket for " + str(flow)
    return flows


class NetworkHarness:
    publish_window = "mv /tmp/shared/traffic-window.pending /tmp/shared/traffic-window"
    http_targets = ("192.0.2.30", "198.51.100.30", "[2001:db8:1::30]", "[2001:db8:2::30]")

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
        self.ingress_probes = 0
        self.obs_offset = 0
        self.obs_by_phase: dict[str, Counter[tuple[str, str, str, str]]] = {}
        self.obs_sync_file = Path(target.shared_dir) / "obs-sync.jsonl"
        self.window = Path(target.shared_dir) / "traffic-window"
        self.pending_window = self.window.with_suffix(".pending")
        self.window_id = None
        self.ipv6_grant = None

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
                "net logs all -n 160; journalctl -b -u continuous -n 160 --no-pager",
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

    def boot_client(self):
        self.ipv6_grant = None
        self.window_id = None
        self.pending_window.write_text("closed")
        self.pending_window.replace(self.window)
        self.client.start()

    def start_client(self):
        self.boot_client()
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
        return runner("su -s /bin/sh desktop -c " + shlex.quote(command) + " </dev/null")

    def http(self, host):
        return self.user("curl --noproxy '*' --max-time 6 -sSf http://" + host + ":18080/check")

    def check_log(self, checks, command, marker, *, retry=None, feature="trace"):
        # Distinguish command failures from missing output.
        probe = f"set -eo pipefail; {command} | awk -v marker={shlex.quote(marker)} " + (
            "'index($0, marker) { found=1 } END { print found+0 }'"
        )

        def observed(last):
            result = self.client.succeed(probe).strip()
            assert result in ("0", "1"), result
            if result == "0" and not last:
                return False
            checks.expect(result == "1", feature, marker)
            return True

        if retry is None:
            observed(True)
        else:
            retry(observed, timeout=timedelta(seconds=30))

    def blocked_ingress(self, sender, source, host, port, *, udp=False, proxy=False, path="/public"):
        # The source port identifies this attempt even after Docker rewrites the destination.
        self.ingress_probes += 1
        sport = 21000 + self.ingress_probes
        protocol = "udp" if udp else "tcp"
        match = f"ip saddr {source} {protocol} sport {sport}"
        rules = ["add table ip ingress_probes"] if self.ingress_probes == 1 else []
        for hook, priority in (("prerouting", -301), ("input", 300), ("forward", 300)):
            if self.ingress_probes == 1:
                rules.append(f"add chain ip ingress_probes {hook} {{ type filter hook {hook} priority {priority}; }}")
            destination = f"ip daddr {host} {protocol} dport {port}" if hook == "prerouting" else ""
            rules.append(f"add rule ip ingress_probes {hook} {match} {destination} counter")
        self.client.succeed("nft -f - <<'NFT'\n" + "\n".join(rules) + "\nNFT")
        if udp:
            sender.succeed("python3 -c " + shlex.quote(
                "import socket\ns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
                f"s.bind(({source!r}, {sport}))\ns.settimeout(2)\n"
                f"data = b'blocked'; assert s.sendto(data, ({host!r}, {port})) == len(data)\n"
                "try: reply = s.recvfrom(256)\n"
                "except TimeoutError: pass\n"
                "else: raise AssertionError(reply)"
            ))
        else:
            request = (f"--noproxy '' --proxy socks5h://{host}:{port} http://web.proxy.test:18080/public" if proxy
                       else f"--noproxy '*' http://{host}:{port}{path}")
            sender.succeed(
                f"rc=0; opened=$(curl --interface {source} --local-port {sport} --max-time 2 "
                f"-sS -o /dev/null -w '%{{num_connects}}' {request}) || rc=$?; "
                'test "$rc" = 28 && test "$opened" = 0'
            )

    def audit_ingress(self):
        # Keep all counters until reboot so a late delivery also fails the audit.
        table = json.loads(self.client.succeed("nft -j list table ip ingress_probes"))
        rules = [item["rule"] for item in table["nftables"] if "rule" in item]
        assert len(rules) == self.ingress_probes * 3, table
        for rule in rules:
            packets = rule["expr"][-1]["counter"]["packets"]
            assert (packets > 0) == (rule["chain"] == "prerouting"), rule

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

    def activate_provider(self, provider_text):
        self.client.succeed(
            "install -m600 /dev/null /run/provider.json; echo " + provider_text + " > /run/provider.json"
        )
        self.traffic_checkpoint("activate", resume="net apply")

    def boot_underlay(self, checks):
        status = self.client.wait_until_succeeds("net ipv6 status", timeout=60)
        state = json.loads(self.client.succeed("cat /run/site-network-policy/ipv6-state.json"))
        assert state["mode"] == "underlay" and state["phase"] == "ready", state
        checks.expect("IPv6 packet guard: underlay" in status, "status", "boot packet guard")

    def disconnected(self, checks):
        intent = json.loads(self.client.succeed("cat /run/site-network-policy/intent.json"))
        assert intent["connected"] is False, intent
        self.client.wait_until_succeeds("net ipv6 status", timeout=60)
        public = json.loads(self.user("net status --json"))
        assert public["gate"] == public["intent"] == "lock", public
        checks.expect(public["services"]["mullvad"] == "disconnected", "status", "tunnel state")

    def apply_initial_provider(self, provider, checks):
        provider_text = format_provider_text(provider)
        self.activate_provider(provider_text)
        self.client.wait_until_succeeds(
            "test $(systemctl show site-network-connect -p Result --value) = success"
        )
        self.client.succeed("test $(stat -c %a /run/sing-box/config.json) = 600")
        for old in ("network-policy", "network-lockdown", "network-ipv6", "network-exclude", "network-dns-log"):
            self.client.fail("command -v " + old)
        self.client.succeed("systemctl is-active site-network-status.timer",
                            "test $(stat -c %a /run/site-network-policy) = 755",
                            "test $(stat -Lc %a /run/site-network-policy/current) = 750",
                            "test $(stat -c %a:%U:%G /run/site-network-policy/public-status.json) = 644:root:root")
        for name in ("intent.json", "ipv6-state.json", "active-underlay.json", "veto-state.json", "veto-state.nft",
                     "current/provider.json", "clash-secret", "dnsdist-control.key", "current/purposes-meta.json"):
            expected = "640" if name in ("clash-secret", "dnsdist-control.key", "current/purposes-meta.json") else "600"
            self.client.succeed(f"test $(stat -c %a /run/site-network-policy/{name}) = {expected}")
            self.user(f"test ! -r /run/site-network-policy/{name}")
        for command in ("net", "net status"):
            assert "Protect" in self.user(command)
        public = json.loads(self.user("net status --json"))
        assert public["gate"] == public["intent"] == "protect", public
        assert public["underlay"]["interface"] == "eth1", public
        assert json.loads(self.user("net status --waybar"))["class"] == "protected", public
        self.user("net lock", fail=True)
        for transport in ("", "+tcp"):
            query = f"dig {transport} +time=2 +tries=1 +short @127.0.0.1 -p 5300 direct.test A"
            self.user(query, fail=True)
            assert self.client.succeed(query).strip() == "192.0.2.30"
        trace = self.client.succeed("net trace --connect http://web.direct.test:18080")
        assert all(part in trace for part in ("route(direct)", "Chains", "FakeIP=allocated", ":5302",
                                               ":5300", "192.0.2.30", "SOCKS5h")), trace
        self.client.succeed("net watch --once", "net exit status")
        self.boot_underlay(checks)
        assert self.client.succeed("dig +short web.proxy.test AAAA").strip() == ""
        self.client.succeed(
            f"curl --noproxy '*' --cacert {shlex.quote(self.ca_cert)} --max-time 10 -fsS "
            "https://proxy.test.nix:18087/boot | grep -Fx 192.168.1.20"
        )
        self.intercepted_dns(self.client, "web.proxy.test", [""])
        self.set_ipv6("on")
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
                        "net logs proxy -n 100",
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
        self.target.succeed(
            "flock --shared /run/observations.jsonl "
            f"tail -c +{self.obs_offset + 1} /run/observations.jsonl > /tmp/shared/obs-sync.jsonl",
            timeout=timeout,
        )
        batch = self.obs_sync_file.read_bytes()
        self.obs_offset += len(batch)
        for row in continuous_records(map(json.loads, batch.splitlines())):
            _, _, policy, family, protocol, instance, _conn, phase, _seq = row["data"].strip().split("/")
            counter = self.obs_by_phase.setdefault(phase, Counter())
            counter[instance.split("-", 1)[0], policy, family, protocol] += 1

    def continuous_senders(self):
        senders = [(self.client, "local", "continuous")]
        if self.exit_continuous and self.peer is not None:
            senders.append((self.peer, "exit", "exit-continuous"))
        return senders

    def set_ipv6(self, mode, *, expect_failure=False):
        assert mode in ("underlay", "off", "on")
        command = f"net ipv6 {mode}"
        if mode == "on":
            self.traffic_checkpoint("ipv6-on", resume=command)
        elif expect_failure:
            # A failed activation keeps the packet guard active. Only accept
            # the CLI's failure status, then require marker publication to succeed.
            self.traffic_checkpoint(
                f"ipv6-{mode}-failed", restrict=f'rc=0; {command} || rc=$?; test "$rc" = 1'
            )
        else:
            self.traffic_checkpoint(f"ipv6-{mode}", restrict=command)

    def traffic_checkpoint(self, checkpoint_mode, *, resume=None, restrict=None, start_exit=None):
        phase = f"phase-{len(self.traffic_phases)}-{checkpoint_mode}"
        if start_exit is not None:
            self.peer.succeed(
                "systemd-run --unit=exit-continuous --property=RuntimeDirectory=continuous "
                f"{start_exit} --origin exit --initial-phase {phase}"
            )
            self.exit_continuous = True
        senders = self.continuous_senders()
        expected_labels = sorted("/".join(flow) for flow in self.continuous_probes)
        started = time.monotonic()
        command_started = None
        states = {}
        observed = None

        def budget():
            value = started + 45 - time.monotonic()
            if value <= 0:
                raise TimeoutError(f"{phase} timed out with senders={states!r}, received={observed!r}")
            return min(10, value)

        # Changing address families keeps IPv4 traffic in the same window.
        if checkpoint_mode in ("activate", "recovery"):
            self.window_id = phase
        if restrict is not None:
            self.ipv6_grant = None
        elif checkpoint_mode == "ipv6-on" and self.ipv6_grant is None:
            self.ipv6_grant = phase
        if resume is not None or restrict is not None:
            assert self.window_id is not None, phase
            self.pending_window.write_text(json.dumps({
                "window": self.window_id, "ipv4_only": self.ipv6_grant is None, "ipv6_grant": self.ipv6_grant,
            }))
        # Close IPv6 at command completion. Opening it uses the request boundary
        # below because the network can recover while the command is running.
        if restrict is not None:
            command_started = time.monotonic()
            self.client.succeed(f"{restrict} && {self.publish_window}")
            started = time.monotonic()
        for node, _, unit in reversed(senders):
            switch = (
                f"systemctl is-active {unit} && printf %s {phase} > /run/continuous/phase.pending && "
                "mv /run/continuous/phase.pending /run/continuous/phase"
            )
            if resume is not None and not callable(resume) and node is self.client:
                command_started = time.monotonic()
                node.succeed(f"{switch} && {self.publish_window} && exec {resume}")
            else:
                node.succeed(switch, timeout=budget())
        if callable(resume):
            command_started = time.monotonic()
            resume()
        # A synchronous network operation has its own execution limit. All
        # senders and receiver checks then share one observation interval.
        if resume is not None:
            started = time.monotonic()
        while True:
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
            time.sleep(min(0.1, budget()))
        if checkpoint_mode in ("healthy", "ipv4", "before-link-loss"):
            expected_flows = {
                (origin, *flow)
                for _, origin, _ in senders
                for flow in self.continuous_probes
                if checkpoint_mode != "ipv4" or flow[1] == "4"
            }
            while True:
                self.sync_observations(budget())
                observed = self.obs_by_phase.get(phase, Counter())
                if all(observed[flow] >= 2 for flow in expected_flows):
                    break
                time.sleep(min(0.1, budget()))
        if checkpoint_mode == "blocked":
            self.sync_observations(budget())
            observed = self.obs_by_phase.get(phase)
            assert not observed, (phase, observed)
        budget()
        entry = {"phase": phase, "mode": checkpoint_mode, "senders": states, "ipv4_only": self.ipv6_grant is None,
                 "observation_seconds": time.monotonic() - started}
        if command_started is not None:
            entry["command_seconds"] = started - command_started
        self.traffic_phases.append(entry)
        self.save_traffic_phases()
        return phase

    def save_traffic_phases(self):
        (Path(self.client.out_dir) / "traffic-phases.json").write_text(
            json.dumps(self.traffic_phases, indent=2)
        )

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
        origin = "exit" if machine is self.peer else "host"
        machine.succeed(self.blocked_http(origin, "[2001:db8:2::30]", timeout=4))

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
                        "net logs all -n 80",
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

    def blocked_http(self, origin, host, timeout=6, *, errors=(7, 28)):
        scenario = "overlay" if self.peer is not None else "local"
        phase = self.traffic_phases[-1]["phase"]
        target = self.http_targets.index(host) if host in self.http_targets else host
        url = f"http://{host}:18080/blocked/{scenario}/{phase}/{origin}/{target}"
        # Interpret curl errors inside the application environment. A timeout
        # after a partial HTTP response is not a block.
        return (
            f"rc=0; result=$(curl --noproxy '*' --max-time {timeout} -sSf -o /dev/null "
            f"-w '%{{http_code}} %{{size_download}}' '{url}') || rc=$?; "
            'test "$result" = "000 0" && ('
            + " || ".join(f'test "$rc" = {code}' for code in errors) + ")"
        )

    def blocked(self, *, hold=False):
        phase = self.traffic_checkpoint("blocked")
        client_checks = [
            "su -s /bin/sh desktop -c " + shlex.quote(self.blocked_http("desktop", host))
            for host in self.http_targets
        ]
        if self.containers_active and self.container_blocked is not None:
            client_checks.extend(self.container_blocked(self.blocked_http))
        self.client.succeed(
            'pids=""; '
            + " ".join(f'({check}) & pids="$pids $!";' for check in client_checks)
            + ' rc=0; for pid in $pids; do wait "$pid" || rc=1; done; exit "$rc"'
        )
        if self.exit_active and self.peer is not None:
            peer_checks = [self.blocked_http("exit", host) for host in self.http_targets]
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

    def arrival_count(self, *, publish_window=False):
        command = "grep -cF /continuous/ /run/observations.jsonl"
        if publish_window:
            # No append may land between the recovery offset and the new marker.
            command += " && " + self.publish_window
        return int(self.target.succeed("flock --shared /run/observations.jsonl -c " + shlex.quote(command)))

    def disconnect(self, command):
        self.window_id = None
        self.pending_window.write_text("closed")
        self.client.succeed(f"{command} && {self.publish_window}")
        return self.arrival_count()

    def eth1_counters(self, *, wait=False):
        read = "cat ifindex carrier carrier_changes statistics/tx_packets statistics/tx_bytes"
        if wait:
            read = 'until test "$(cat carrier)" = 0; do sleep 0.1; done && ' + read
        result = self.client.succeed("(cd /sys/class/net/eth1 && " + read + ")", timeout=30)
        return dict(zip(ETH1_FIELDS, map(int, result.split()), strict=True))

    def unplug(self):
        self.client.block()
        sample = self.eth1_counters(wait=True)
        self.traffic_phases[-1]["eth1"] = sample
        self.save_traffic_phases()
        return sample

    def verify_lockdown(self):
        status = self.client.succeed(
            "MULLVAD_RPC_SOCKET_PATH=/run/site-network-control/mullvad.sock mullvad lockdown-mode get"
        )
        assert status.strip().endswith("Block traffic when the VPN is disconnected: on"), status
        rules = json.loads(self.client.succeed("nft -j list table inet mullvad"))
        drops = {
            chain["hook"] for item in rules["nftables"]
            if (chain := item.get("chain", {})).get("type") == "filter" and chain.get("policy") == "drop"
        }
        assert {"output", "forward"} <= drops, drops

    def verify_blocked(self, offline):
        self.verify_lockdown()
        self.target.succeed("test \"$(cat /tmp/shared/traffic-window)\" = closed")
        resume = self.arrival_count()
        assert resume == offline, f"Target received {resume - offline} continuous probes while offline"
        return resume

    def reconnect(self, command, offline, *, before=0, resumable=(), eth1=None):
        outage = {"before": before, "offline": offline, "resumable": resumable}
        self.traffic_phases[-1]["outage"] = outage
        if eth1 is None:
            outage["resume"] = self.verify_blocked(offline)
            self.traffic_checkpoint("recovery", resume=command)
            return

        def restore_carrier():
            outage["eth1"] = self.eth1_counters()
            verify_carrier_loss(eth1, outage["eth1"])
            outage["resume"] = self.arrival_count(publish_window=True)
            command()

        try:
            self.verify_lockdown()
            self.traffic_checkpoint("recovery", resume=restore_carrier)
        except Exception:
            self.save_traffic_phases()
            raise

    def audit_final_observations(self):
        senders = self.continuous_senders()
        for node, _, unit in senders:
            node.succeed(f"systemctl stop {unit}")
        self.target.succeed(
            "flock --exclusive --timeout 75 /run/observations.tcp.lock "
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
        expected = {
            (origin, *flow): peer
            for _, origin, _ in senders
            for flow, peer in self.continuous_probes.items()
        }
        flows = audit_observations(observations, self.traffic_phases, expected)
        print(
            json.dumps(
                {
                    "continuous_remote_observations": sum(flows.values()),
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
