"""Network input ownership, physical egress and configuration transitions."""
import base64
import copy
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import errno
import fcntl
import io
from itertools import count
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import tempfile
import threading
import time
import tomllib
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.fixtures import vm_network_fixture as fixture
from tests.fixtures.network_fixture import dns_server, serve, socks_server
from tests.support import ROOT, load_script
from tests.upgrade import Checks, checks
from tests.vm.network_common import NetworkHarness, audit_observations, continuous_records
from tests.vm.notifications import NetworkNotifications

renderer = load_script("network/render.py")
runtime = load_script("network/runtime_policy.py")
underlay = load_script("network/underlay.py")
compiler = load_script("network/domain_policy.py")
lockdown = load_script("network/lockdown.py")
run_excluded = load_script("network/run_excluded.py")
ipv6_mod = load_script("network/ipv6.py")
docker_network = load_script("network/docker_network.py")
boot_veto = load_script("network/boot_veto.py")
net = load_script("network/net_cli.py")
public = runtime.public_status


@contextmanager
def fifo_timeout():
    def timed_out(_signum, _frame):
        raise TimeoutError("blocked opening a policy FIFO")

    previous_handler = signal.signal(signal.SIGALRM, timed_out)
    try:
        signal.alarm(5)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)


class DockerBridgeRouting(unittest.TestCase):
    def setUp(self):
        self.links = {"docker0", "br-pruned", "br-compose"}
        self.keep = dict(dst="172.17.0.0/16", dev="docker0", prefsrc="172.17.0.1")
        self.pruned = dict(dst="172.19.0.0/16", dev="br-pruned", prefsrc="172.19.0.1")
        self.compose = dict(dst="fd12:3456:789a::/64", dev="br-compose")
        self.main = {"-4": [self.keep, self.pruned], "-6": [self.compose]}
        self.table = {"-4": [self.keep], "-6": []}
        self.writes = []
        self.before_write = lambda: self.links.discard("br-pruned")
        self.failure = None
        self.sysctl = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.multiple(docker_network.ipv6, SYSCTL=self.sysctl, ipv4_only=lambda: False))
        api = self.enterContext(mock.patch.object(docker_network, "Docker"))
        response = api.return_value.getresponse.return_value
        response.status = 200
        # The Docker inventory may still list a bridge already gone from the kernel.
        response.read.return_value = json.dumps([
            dict(Driver="bridge", Options={"com.docker.network.bridge.name": name},
                 IPAM={"Config": [{"Gateway": "fd12:3456:789b::1", "Subnet": "fd12:3456:789b::/64"}]})
            for name in self.links
        ])
        self.enterContext(mock.patch.object(docker_network, "run", side_effect=self.ip))

    def ip(self, *command, check=True):
        if command == ("ip", "-j", "address", "show"):
            rows = [dict(ifname=name, addr_info=[]) for name in self.links]
        elif command[2:6] == ("-j", "route", "show", "table"):
            table = {"main": self.main, "64500": self.table}[command[-1]]
            rows = [route for route in table[command[1]] if route["dev"] in self.links]
        else:
            # Docker prunes after the inventory has been read, just before ip applies it.
            self.writes.append(command)
            self.before_write()
            if self.failure:
                raise self.failure
            device = command[command.index("dev") + 1]
            if device not in self.links:
                raise subprocess.CalledProcessError(1, command, stderr=f'Cannot find device "{device}"')
            self.assertEqual(command[2:6], ("route", "replace", "table", "64500"))
            route = dict(dst=command[6], dev=device)
            if "src" in command:
                route["prefsrc"] = command[command.index("src") + 1]
            self.table[command[1]].append(route)
            return
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(rows))

    def assert_surviving_bridges(self):
        bridges, routes = docker_network.reconcile(None)
        self.assertEqual(bridges, ["br-compose", "docker0"])
        self.assertEqual(routes, {("-4", "172.17.0.0/16"): ("docker0", "172.17.0.1"),
                                  ("-6", "fd12:3456:789a::/64"): ("br-compose", None)})
        self.assertEqual(self.table, {"-4": [self.keep], "-6": [self.compose]})

    def test_prune_preserves_existing_route_and_installs_other_bridge(self):
        self.assert_surviving_bridges()
        self.assertEqual(self.writes[0][6:9], ("172.19.0.0/16", "dev", "br-pruned"))

    def test_prune_during_ipv6_route_installation(self):
        self.main["-4"].remove(self.pruned)
        self.main["-6"].insert(0, dict(dst="fd12:3456:789b::/64", dev="br-pruned"))
        self.assert_surviving_bridges()
        self.assertEqual(self.writes[0][1:4], ("-6", "route", "replace"))

    def test_prune_during_ipv6_gateway_restore(self):
        (self.sysctl / "br-pruned").mkdir()
        (self.sysctl / "br-pruned/disable_ipv6").write_text("0")
        self.assert_surviving_bridges()
        self.assertEqual(self.writes[0][1:4], ("-6", "address", "replace"))

    def test_netlink_errors_require_matching_operation_and_changed_target(self):
        down4 = "Error: Device for nexthop is not up."
        down6 = "Error: Nexthop device is not up."
        source4 = "Error: Invalid prefsrc address."
        source6 = "Error: Invalid source address."
        removed6 = "Error: ipv6: device is going away."
        diagnostics = (down4, down6, source4, source6, removed6, "RTNETLINK answers: Operation not permitted",
                       "Error: ipv6: IPv6 is disabled on this device.", "Error: Invalid gateway address.")
        self.table["-6"].append(self.compose)
        prune = self.before_write

        def check(operation, *applicable):
            for removed in (False, True):
                self.before_write = prune if removed else lambda: None
                for reason in diagnostics:
                    with self.subTest(operation=operation, reason=reason, removed=removed):
                        self.links.add("br-pruned")
                        self.writes.clear()
                        self.failure = subprocess.CalledProcessError(2, "ip", stderr=reason)
                        if removed and reason in applicable:
                            self.assert_surviving_bridges()
                        else:
                            with self.assertRaises(subprocess.CalledProcessError) as error:
                                docker_network.reconcile(None)
                            self.assertIs(error.exception, self.failure)
                        self.assertEqual(len(self.writes), 1)

        check("IPv4 route with src", down4, source4)
        del self.pruned["prefsrc"]
        check("IPv4 route", down4)
        self.main["-4"].remove(self.pruned)
        route = dict(dst="fd12:3456:789b::/64", dev="br-pruned")
        self.main["-6"].append(route)
        check("IPv6 route", down6)
        route["prefsrc"] = "fd12:3456:789b::1"
        check("IPv6 route with src", down6, source6)
        (self.sysctl / "br-pruned").mkdir()
        (self.sysctl / "br-pruned/disable_ipv6").write_text("0")
        check("IPv6 gateway address", removed6)

    def test_failed_delete_requires_confirmation_of_route_removal(self):
        self.main["-4"].remove(self.pruned)
        self.table["-4"].append(self.pruned)
        self.table["-6"].append(self.compose)
        self.failure = subprocess.CalledProcessError(2, "ip", stderr="RTNETLINK answers: No such process")
        self.before_write = lambda: None
        with self.assertRaises(subprocess.CalledProcessError):
            docker_network.reconcile(None)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0][2:7], ("route", "del", "table", "64500", "172.19.0.0/16"))

        def remove_route():
            self.links.remove("br-pruned")
            self.table["-4"].remove(self.pruned)

        self.before_write = remove_route
        self.assert_surviving_bridges()

    def test_unrelated_change_and_real_errors_are_fatal(self):
        for reason in ('Cannot find device "br-pruned"', "RTNETLINK answers: Operation not permitted",
                       "Error: invalid argument"):
            self.writes.clear()
            self.links.update(("br-pruned", "br-compose"))
            drop = "br-compose" if reason.startswith("Cannot") else "br-pruned"
            self.before_write = lambda name=drop: self.links.discard(name)
            self.failure = subprocess.CalledProcessError(1, "ip", stderr=reason)
            with self.subTest(reason=reason), self.assertRaises(subprocess.CalledProcessError) as error:
                docker_network.reconcile(None)
            self.assertIs(error.exception, self.failure)
            self.assertEqual(len(self.writes), 1)

    def test_continuous_source_changes_exhaust_reconciliation(self):
        addresses = iter((2, 3, 4))
        self.before_write = lambda: self.pruned.update(prefsrc=f"172.19.0.{next(addresses)}")
        self.failure = subprocess.CalledProcessError(2, "ip", stderr="Error: Invalid prefsrc address.")
        with self.assertRaises(subprocess.CalledProcessError) as error:
            docker_network.reconcile(None)
        self.assertIs(error.exception, self.failure)
        self.assertEqual([command[-1] for command in self.writes], ["172.19.0.1", "172.19.0.2", "172.19.0.3"])


class NotificationDelivery(unittest.TestCase):
    def setUp(self):
        self.now = self.api_ready = self.bark_ready = 0
        clock = self.enterContext(mock.patch("tests.vm.notifications.time"))
        clock.monotonic.side_effect = lambda: self.now
        clock.sleep.side_effect = self.advance
        self.sends = []
        self.command_error = None
        self.upgrade = Checks("vm-network-local", {"notification_recovery": "Bark failed"})
        self.result = dict(channel="bark", delivered=True, attempts=1)
        self.receipt = dict(peer="192.168.1.20", status=200, path="/3/device/synthetic-apns-token",
                            body={"aps": {"alert": {"body": "通知"}}})
        self.events = [self.receipt]
        self.exit = mock.Mock()
        client = SimpleNamespace(execute=self.execute, wait_for_unit=mock.Mock())
        target = SimpleNamespace(succeed=self.read_events)
        self.bark = NetworkNotifications(client, target, self.exit, python="python3", curl="curl", ca="ca.pem")

    def advance(self, seconds):
        self.now += seconds
        self.assertLess(self.now, 400, "notification readiness did not terminate")

    def execute(self, command, *, timeout):
        if "/notify/local" in command:
            self.assertIn("sender", command)
            self.assertIn("/run/site-notifications/send.sock", command)
            return 0, "400" if self.now >= self.api_ready else "503"
        if "/healthz" in command:
            self.assertIn("docker exec site-apprise", command)
            return 0, "200 ok" if self.now >= self.bark_ready else "200 starting"
        self.assertIn("bark", command)
        self.sends.append((self.now, timeout))
        return self.command_error or (int(not self.result["delivered"]), json.dumps({"channels": [self.result]}))

    def read_events(self, command):
        if "wc -l" in command:
            return "4"
        self.assertIn("tail -n +5 ", command)
        return "\n".join(map(json.dumps, self.events))

    def recover(self, policy=None):
        self.bark.check_notification_recovery("通知", policy or self.upgrade, ready_timeout=90, send_timeout=120)

    def test_startup_and_recovery_wait_before_one_send(self):
        self.api_ready, self.bark_ready = 28, 45
        self.bark.startup("通知")
        self.api_ready, self.bark_ready = 73, 132
        self.recover()
        self.assertEqual(self.sends, [(45, 180), (132, 120)])
        self.assertFalse(self.upgrade.failed)
        self.exit.succeed.assert_not_called()

    def test_readiness_deadline_covers_both_probes(self):
        self.api_ready, self.bark_ready = 208, 300
        with self.assertRaisesRegex(TimeoutError, "Apprise API.*503"):
            self.bark.check_notification_recovery("通知", self.upgrade, ready_timeout=180, send_timeout=180)
        self.assertEqual(self.now, 180)
        with self.assertRaisesRegex(TimeoutError, "Bark.*200 starting"):
            self.recover()
        self.assertEqual(self.now, 270)
        self.assertEqual(self.sends, [])

    def test_invalid_delivery_is_not_retried_or_downgraded(self):
        for events in ([], [self.receipt | {"peer": "192.168.1.10"}], [self.receipt | {"status": 500}],
                       [self.receipt | {"body": {"aps": {"alert": {"body": "其他"}}}}]):
            self.events = events
            with self.subTest(events=events), self.assertRaises(AssertionError):
                self.recover()
        for attempts, status in ((3, 503), (2, 424)):
            self.result.update(delivered=False, attempts=attempts, httpStatus=status)
            self.sends.clear()
            with self.subTest(result=self.result), self.assertRaises(AssertionError):
                self.recover()
            self.assertEqual(self.sends, [(0, 120)])
        self.command_error = (124, "timeout")
        with self.assertRaisesRegex(AssertionError, "通知.*124"):
            self.recover()
        self.exit.succeed.assert_not_called()

    def test_recovery_requires_independent_fixture_evidence_before_policy(self):
        health = dict(peer="192.168.1.20", status=200, path="/fixture-health", body={})
        self.result.update(delivered=False, attempts=3, httpStatus=424)
        for events in ([], [self.receipt], [health, self.receipt], [health | {"peer": "192.168.1.10"}]):
            self.events = events
            with self.subTest(events=events), self.assertRaises(AssertionError):
                self.recover()
        self.events = [health]
        for status in (None, 424):
            self.result["httpStatus"] = status
            self.exit.succeed.reset_mock()
            with self.assertRaisesRegex(AssertionError, "notification_recovery"):
                self.recover(Checks())
            self.upgrade.failed.clear()
            self.recover()
            self.assertEqual(self.upgrade.failed, {"Bark failed"})
            self.assertEqual(self.exit.succeed.call_count, 2)
            self.assertIn("/fixture-health", self.exit.succeed.call_args.args[0])


class TrafficAudit(unittest.TestCase):
    def test_udp_delivery_at_the_disconnect_boundary(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log, window = root / "observations.jsonl", root / "traffic-window"
        self.enterContext(mock.patch.multiple(fixture, OBSERVATIONS=log, TRAFFIC_WINDOW=window))
        handling, release = threading.Event(), threading.Event()

        def delayed_reply(request, peer, _server):
            data, sock = request
            handling.set()
            if release.wait(timeout=5):
                sock.sendto(data, peer)

        observer = fixture.UDPObserver(("127.0.0.1", 0), delayed_reply)
        self.enterContext(fixture.serve(observer))
        self.addCleanup(release.set)
        client = self.enterContext(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        client.settimeout(5)
        client.connect(observer.server_address)
        packets = [f"/continuous/direct/4/udp/local-first/1/online/{i}\n".encode() for i in range(1, 5)]
        packets.append(b"/continuous/direct/4/udp/local-first/1/recovery/5\n")
        window.write_text(json.dumps(dict(window="online", ipv4_only=False, ipv6_grant="dual")))
        client.send(packets[0])
        self.assertTrue(handling.wait(timeout=5))

        # The disconnect checkpoint can read the delivery while the reply is pending.
        window.write_text("closed")
        with log.open() as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            snapshot = [json.loads(line) for line in handle]
        release.set()
        self.assertEqual(client.recv(512), packets[0])
        reopened = json.dumps(dict(window="recovery", ipv4_only=True, ipv6_grant=None))
        for packet, marker in zip(packets[1:], ("closed", "{", None, reopened), strict=True):
            if marker is None:
                window.unlink()
            else:
                window.write_text(marker)
            client.send(packet)
            self.assertEqual(client.recv(512), packet)

        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(snapshot, rows[:1])
        self.assertEqual([row["data"].encode() for row in rows], packets)
        self.assertEqual([row["window"] for row in rows], ["online", "closed", None, None, "recovery"])
        self.assertEqual([(row["ipv4_only"], row["ipv6_grant"]) for row in (rows[0], rows[-1])],
                         [(False, "dual"), (True, None)])
        self.assertTrue(all(row["received"] <= row["time"] for row in rows))
        self.assertTrue(all((row["peer"], row["peerPort"]) == client.getsockname() for row in rows))
        for row in rows[1:-1]:
            with self.subTest(row=row), self.assertRaises(AssertionError):
                list(continuous_records([row]))

    def test_checkpoint_observes_all_flows_after_command_completion(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        probes = root / "probes.json"
        probes.write_text(json.dumps([
            dict(policy="direct", family="4", protocol=kind, peer="192.168.1.10")
            for kind in ("tcp", "udp")
        ]))
        clock = self.enterContext(mock.patch("tests.vm.network_common.time"))
        command_seconds = 46
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds
            self.assertLess(now, 120, "checkpoint exceeded the simulated scenario")

        clock.monotonic.side_effect = lambda: now
        clock.sleep.side_effect = advance
        failure = RuntimeError("network configuration failed")

        def run(*, last_ready=0, error=None):
            nonlocal now
            now = 0

            def command(_command, *, timeout=None):
                if harness.pending_window.exists():
                    harness.pending_window.replace(harness.window)
                    advance(command_seconds)
                    if error is not None:
                        raise error

            def sender(tcp_ready, udp_ready):
                def status(_command, *, timeout):
                    phase = json.loads(harness.window.read_text())["window"]
                    return 0, "\n".join(
                        json.dumps(dict(flow=f"direct/4/{kind}", phase=phase,
                                        attempts=2 if now >= command_seconds + ready else 1))
                        for kind, ready in (("tcp", tcp_ready), ("udp", udp_ready))
                    )
                return status

            client = SimpleNamespace(out_dir=root, succeed=command, execute=sender(0, 1))
            peer = SimpleNamespace(succeed=mock.Mock(), execute=sender(2, last_ready))
            harness = NetworkHarness(client=client, peer=peer, target=SimpleNamespace(shared_dir=root),
                                     upstream=None, runtime=None, ca_cert=None, continuous_probes=probes)
            harness.exit_continuous = True
            harness.traffic_checkpoint("recovery", resume="net protect")

        with self.subTest("slow command and staggered readiness"):
            run(last_ready=4)
            self.assertGreaterEqual(now, command_seconds + 4)
        with self.subTest("stalled exit UDP"):
            with self.assertRaises(TimeoutError):
                run(last_ready=float("inf"))
            self.assertAlmostEqual(now, command_seconds + 45)
        with self.subTest("command failure"):
            with self.assertRaises(RuntimeError) as raised:
                run(error=failure)
            self.assertIs(raised.exception, failure)
            self.assertEqual(now, command_seconds)

    def test_link_recovery_manual_disconnect_and_reboot(self):
        checkpoints = []
        phase_ids = count()
        local, peer = "local-first", "exit-peer"
        sources = {"4": "192.168.1.10", "6": "2001:db8:10::10"}
        expected = {(origin, "direct", family, kind): sources[family]
                    for origin in ("local", "exit") for family in sources for kind in ("tcp", "udp")}
        expected["local", "proxy", "4", "udp"] = "192.168.1.20"
        expected["local", "proxy", "6", "udp"] = "2001:db8:10::20"

        def checkpoint(mode, *, instance=local, ipv4_only=False, history=checkpoints, **details):
            phase = f"{next(phase_ids)}-{mode}"
            senders = {
                origin: [{"instance": sender, "flow": f"{policy}/{family}/{kind}", "phase": phase}
                         for owner, policy, family, kind in expected if owner == origin]
                for origin, sender in (("local", instance), ("exit", peer))
            }
            history.append({"phase": phase, "mode": mode, "senders": senders, "ipv4_only": ipv4_only, **details})
            return phase

        checkpoint("blocked", ipv4_only=True)
        start = checkpoint("activate", ipv4_only=True)
        first_grant = checkpoint("ipv6-on")

        def received(phase, window, seq, kind="tcp", sender=local, connection=1, family="4",
                     ipv4_only=False, grant=first_grant, policy="direct"):
            address = expected[sender.split("-")[0], policy, family, kind]
            return {"kind": kind, "window": window, "ipv4_only": ipv4_only, "peer": address, "peerPort": 8241,
                    "ipv6_grant": None if ipv4_only else grant,
                    "stream": f"{sender}-{family}-{connection}" if kind == "tcp" else None,
                    "data": f"/continuous/{policy}/{family}/{kind}/{sender}/{connection}/{phase}/{seq}\n"}

        rows = [received(start, start, 2371, ipv4_only=True)]
        online = checkpoint("before-link-loss")
        rows.extend(received(online, start, seq, kind, sender, family=family)
                    for seq in range(2372, 2383) for kind in ("tcp", "udp") for sender in (local, peer)
                    for family in sources)
        first_loss = len(rows)
        stopping = checkpoint("link-loss")
        blocked = checkpoint("blocked", outage=dict(before=first_loss, offline=first_loss, resume=first_loss,
                                                     resumable=(online, stopping)))
        first_recovery = checkpoint("recovery")
        rows.append(received(online, first_recovery, 2383, family="6"))
        for family, seq in (("4", 4375), ("6", 4397)):
            rows.extend(received(first_recovery, first_recovery, i, "udp", family=family, policy="proxy")
                        for i in range(seq - 11, seq))
        rows.append(received(first_recovery, first_recovery, 2384, sender=peer, connection=2))
        # The IPv4 request is still outstanding when the link drops again.
        between = len(checkpoints)
        eth1 = dict(ifindex=3, carrier=0, carrier_changes=7, tx_packets=12000, tx_bytes=5000000)
        next_online = checkpoint("before-link-loss", eth1=eth1)
        unplug = len(rows)
        next_stopping = checkpoint("carrier-loss")
        # Both proxy datagrams were already in flight when eth1 lost carrier.
        rows.append(received(next_online, first_recovery, 4375, "udp", policy="proxy"))
        rows.append(received(next_online, first_recovery, 4397, "udp", family="6", policy="proxy"))
        loss = len(rows)
        cable_blocked = checkpoint("blocked", outage=dict(before=unplug, offline=unplug, resume=loss,
                                   resumable=(next_online, next_stopping), eth1=eth1.copy()))
        recovery = checkpoint("recovery")
        after_recovery = len(checkpoints)
        pending = received(online, recovery, 2383)
        rows += [pending, received(recovery, recovery, 2384, connection=2)]
        rows.append(received(next_online, recovery, 2385, sender=peer, connection=2))
        # IPv4 can cross an address-family boundary within an open window.
        restricted = len(rows)
        failed = checkpoint("ipv6-off-failed", ipv4_only=True)
        rows.append(received(recovery, recovery, 2385, connection=2, ipv4_only=True))
        off = checkpoint("ipv6-off", ipv4_only=True)
        rows.append(received(off, recovery, 2386, connection=3, ipv4_only=True))
        dual = checkpoint("ipv6-on")
        rows.append(received(dual, recovery, 2385, family="6", connection=2, grant=dual))
        rows.append(received(online, recovery, 2383, sender=peer, grant=dual))
        checkpoint("ipv6-underlay", ipv4_only=True)
        manual = len(rows)
        disconnected = checkpoint("blocked", ipv4_only=True,
                                  outage=dict(before=0, offline=manual, resume=manual, resumable=()))
        connect = checkpoint("recovery", ipv4_only=True)
        rows.append(received(connect, connect, 2387, connection=4, ipv4_only=True))
        underlay = checkpoint("ipv4", ipv4_only=True)
        rows.append(received(underlay, connect, 2388, connection=4, ipv4_only=True))
        transition = checkpoint("transition", ipv4_only=True)
        rows.append(received(transition, connect, 2389, connection=4, ipv4_only=True))
        checkpoint("ipv6-on")
        checkpoint("power-transition")
        checkpoint("blocked", instance="local-next", ipv4_only=True)
        restart = checkpoint("activate", instance="local-next", ipv4_only=True)
        rows.append(received(restart, restart, 1, sender="local-next", ipv4_only=True))
        audit_observations(rows, checkpoints, expected)

        interrupted = checkpoints[:between]
        checkpoint("blocked", history=interrupted, outage=dict(before=0, offline=unplug, resume=unplug, resumable=()))
        reopened = checkpoint("recovery", history=interrupted)
        in_flight = [row | {"window": reopened} for row in rows[unplug:loss]]
        with self.subTest(case="manual disconnect between link losses"), self.assertRaisesRegex(
            AssertionError, "unexpected late delivery"
        ):
            audit_observations(rows[:unplug] + in_flight + [pending],
                               interrupted + checkpoints[between:after_recovery], expected)

        # NetworkManager confirmed disconnection before the last UDP delivery.
        early_disconnect = copy.deepcopy(checkpoints)
        outage = next(entry["outage"] for entry in early_disconnect if entry["phase"] == blocked)
        outage.update(before=first_loss - 1, offline=first_loss - 1)
        with self.assertRaises(AssertionError) as error:
            audit_observations(rows, early_disconnect, expected)
        self.assertEqual(error.exception.args, (outage,))

        for field in ("tx_packets", "tx_bytes", "carrier_changes", "carrier", "ifindex"):
            altered = copy.deepcopy(checkpoints)
            altered[after_recovery - 2]["outage"]["eth1"][field] += 1
            with self.subTest(field=field), self.assertRaisesRegex(AssertionError, "eth1 changed"):
                audit_observations(rows, altered, expected)
        for missing in ("initial", "final"):
            incomplete = copy.deepcopy(checkpoints)
            sample = incomplete[between] if missing == "initial" else incomplete[after_recovery - 2]["outage"]
            del sample["eth1"]
            with self.subTest(missing=missing), self.assertRaisesRegex(AssertionError, "missing carrier evidence"):
                audit_observations(rows, incomplete, expected)

        # An offline TCP delivery consumes the outstanding request.
        tcp = rows[:unplug - 1] + [
            received(first_recovery, first_recovery, 2384, connection=2),
            received(next_online, first_recovery, 2385, connection=2), rows[unplug + 1],
        ]
        audit_observations(tcp, checkpoints[:after_recovery], expected)
        next_request = received(next_online, first_recovery, 2386, connection=2)
        # A new connection may have sent its first request before carrier loss.
        audit_observations(tcp[:-1] + [received(next_online, first_recovery, 2386, connection=3)],
                           checkpoints[:after_recovery], expected)
        for case, deliveries in (
            ("second request before a reply", [tcp[-2], next_request]),
            ("missing request", [next_request, tcp[-1]]),
            ("missing stream", [tcp[-2] | {"stream": None}, tcp[-1]]),
            ("different peer port", [tcp[-2] | {"peerPort": 9123}, tcp[-1]]),
        ):
            with self.subTest(case=case), self.assertRaises(AssertionError):
                audit_observations(tcp[:-2] + deliveries, checkpoints[:after_recovery], expected)
        tcp.append(received(next_online, recovery, 2386, connection=2))
        with self.assertRaisesRegex(AssertionError, "unexpected late delivery"):
            audit_observations(tcp, checkpoints[:after_recovery], expected)

        # Substitute one delivery at a time, preserving all receiver positions.
        def replay(position, replacement):
            altered = rows.copy()
            altered[position] = replacement
            audit_observations(altered, checkpoints, expected)

        for case, position, replacement in (
            ("sent after unplug", unplug, received(next_stopping, first_recovery, 4375, "udp", policy="proxy")),
            ("sent while blocked", unplug, received(cable_blocked, first_recovery, 4375, "udp", policy="proxy")),
            ("early recovery", unplug, received(recovery, first_recovery, 4375, "udp", policy="proxy")),
            ("repeated datagram", unplug, received(next_online, first_recovery, 4374, "udp", policy="proxy")),
            ("old UDP after reconnect", loss, received(next_online, recovery, 4376, "udp", policy="proxy")),
            ("wrong offline exit", unplug, rows[unplug] | {"peer": "192.168.1.10"}),
            ("revoked offline IPv6", unplug + 1, rows[unplug + 1] | {"ipv6_grant": "revoked"}),
            ("manual offline UDP", manual, received(next_online, connect, 4376, "udp", policy="proxy", ipv4_only=True)),
            ("during outage", loss, pending | {"window": "closed"}),
            ("wrong exit", loss + 1, rows[loss + 1] | {"peer": "192.168.1.20"}),
            ("new sender", loss, received(online, recovery, 2383, sender="local-next")),
            ("new socket", loss, received(online, recovery, 2383, connection=2) | {"stream": pending["stream"]}),
            ("new receiver stream", loss, pending | {"stream": "another"}),
            ("repeated sequence", loss, received(online, recovery, 2382)),
            ("missing request", loss, received(online, recovery, 2384)),
            ("duplicate delivery", loss + 1, pending),
            ("second continuation", loss + 1, received(stopping, recovery, 2384)),
            ("stale receiver window", loss + 1, received(first_recovery, first_recovery, 2384, connection=2)),
            ("wrong outage", loss, received(next_online, recovery, 2383)),
            ("continuation without new traffic", loss, received(next_online, recovery, 2384, family="6")),
            ("UDP", loss, received(stopping, recovery, 2383, "udp")),
            ("stable block", loss, received(blocked, recovery, 2383)),
            ("manual disconnect", manual, received(off, connect, 2387, connection=3, ipv4_only=True)),
            ("exit node", manual, received(disconnected, connect, 2386, sender=peer, connection=2, ipv4_only=True)),
            ("boot UDP", manual, received("boot", connect, 2383, "udp", ipv4_only=True)),
            ("stale sender after reboot", -1, received(restart, restart, 2390, ipv4_only=True)),
            ("lost HTTP reply", manual, {"data": f"GET /blocked/local/{disconnected}/compose/1 HTTP/1.1\r\n"}),
        ):
            with self.subTest(case=case), self.assertRaises(AssertionError):
                replay(position, replacement)

        for case, position, replacement in (
            ("boot", 0, received(start, start, 1, family="6", ipv4_only=True)),
            ("late after restriction", restricted, received(recovery, recovery, 2384, family="6", ipv4_only=True)),
            ("failed activation", restricted + 1, received(failed, recovery, 2384, family="6", ipv4_only=True)),
            ("late after enabling", restricted + 2, received(off, recovery, 2384, family="6", connection=2, grant=dual)),
            ("exit reconnect", manual, received(connect, connect, 2383, "udp", peer, family="6", ipv4_only=True)),
            ("underlay", manual + 1, received(underlay, connect, 2386, family="6", connection=3, ipv4_only=True)),
            ("restricted transition", manual + 2,
             received(transition, connect, 2386, family="6", connection=3, ipv4_only=True)),
            ("reboot", -1, received(restart, restart, 1, sender="local-next", family="6", ipv4_only=True)),
        ):
            with self.subTest(case=case), self.assertRaisesRegex(AssertionError, "IPv6 application traffic"):
                replay(position, replacement)

        with self.assertRaisesRegex(AssertionError, "revoked IPv6 grant"):
            replay(restricted + 3, received(online, recovery, 2383, sender=peer, family="6", grant=dual))
        with self.assertRaisesRegex(AssertionError, "missing or revoked IPv6 grant"):
            replay(first_loss, {k: v for k, v in rows[first_loss].items() if k != "ipv6_grant"})
        with self.assertRaisesRegex(AssertionError, "receiver permissions"):
            replay(0, {k: v for k, v in rows[0].items() if k != "ipv4_only"})
        with self.assertRaisesRegex(AssertionError, "sender permissions"):
            audit_observations(rows, [*checkpoints[:-1], checkpoints[-1] | {"ipv4_only": None}], expected)


class NetworkConfiguration(unittest.TestCase):
    def test_provider_supplies_nodes_while_system_owns_routing(self):
        base = {"outbounds": [{"type": "direct", "tag": "direct"}, {"type": "urltest", "tag": "auto"}],
                "route": {"final": "auto"}}
        original = copy.deepcopy(base)
        nodes = [{"type": "socks", "tag": "first"}, {"type": "http", "tag": "second"}]
        result = renderer.combine(base, {"outbounds": nodes})
        self.assertEqual(result["outbounds"][1]["outbounds"], ["first", "second"])
        self.assertEqual(result["outbounds"][2:], nodes)
        self.assertEqual(result["route"], original["route"])
        for provider in ({"outbounds": nodes, "route": {}}, {"outbounds": []},
                         {"outbounds": [{"type": "direct", "tag": "fallback"}]},
                         {"outbounds": [{"type": "socks", "tag": "direct"}]},
                         {"outbounds": [nodes[0], nodes[0]]}):
            with self.subTest(provider=provider), self.assertRaises(ValueError):
                renderer.combine(base, provider)
        endpoint = {"type": "wireguard", "tag": "wireguard-node"}
        endpoints = renderer.combine(base, {"endpoints": [endpoint]})
        self.assertEqual(endpoints["outbounds"][1]["outbounds"], ["wireguard-node"])
        self.assertEqual(endpoints["endpoints"], [endpoint])
        self.assertEqual(base, original)

    def test_physical_egress_tracks_connection_and_address_changes(self):
        links = [{"ifname": n, "flags": ["UP"], "operstate": "UP"} for n in ("wlan0", "wg0-mullvad", "tailscale0")]
        routes = [{"dst": "default", "dev": n, "metric": m} for n, m in (("wg0-mullvad", 0), ("wlan0", 100))]
        addresses = [{"ifname": "wlan0", "addr_info": [{"scope": "global", "local": "192.0.2.2"}]}]
        for address in ("192.0.2.2", "192.0.2.3"):
            addresses[0]["addr_info"][0]["local"] = address
            selected = underlay.select(routes, links, addresses, {"wlan0"})
            config = {"outbounds": [{"type": "direct", "tag": "direct"}]}
            renderer.bind_underlay(config, selected)
            self.assertEqual(config["outbounds"][0]["bind_interface"], "wlan0")
            self.assertEqual(config["outbounds"][0]["inet4_bind_address"], address)
        self.assertIsNone(underlay.select(routes[:1], links, addresses, {"wlan0"}))
        for selected in (None, {"interface": "wlan0"}):
            with self.assertRaises(ValueError):
                renderer.bind_underlay({"outbounds": []}, selected)

    def test_physical_default_requires_a_usable_address_of_its_family(self):
        links = [{"ifname": n, "flags": ["UP"], "operstate": "UNKNOWN"} for n in ("eth0", "eth1")]
        routes = [{"dst": "default", "metric": i, "dev": link["ifname"]} for i, link in enumerate(links)]
        stable = {"scope": "global", "local": "192.0.2.20"}
        addresses = [{"ifname": "eth0", "addr_info": []},
                     {"ifname": "eth1", "addr_info": [stable, stable | {"local": "192.0.2.1", "temporary": True}]}]
        physical = {"eth0", "eth1"}
        for info in ([], [stable | {"tentative": True}], [stable | {"deprecated": True}],
                     [stable | {"local": "169.254.1.2"}], [stable | {"local": "127.0.0.1"}],
                     [stable | {"local": "2001:db8::1"}]):
            with self.subTest(info=info):
                addresses[0]["addr_info"] = info
                selected = underlay.select(routes, links, addresses, physical, family=4)
                self.assertEqual((selected["interface"], selected["ipv4"]), ("eth1", "192.0.2.20"))
        self.assertEqual(underlay.select(routes, links, addresses, physical, family=6)["interface"], "eth0")
        addresses[0]["addr_info"] = [stable | {"local": "192.0.2.10"}]
        self.assertEqual(underlay.select(routes, links, addresses, physical, family=4)["interface"], "eth0")
        links[0]["operstate"] = "DOWN"
        self.assertEqual(underlay.select(routes, links, addresses, physical, family=4)["interface"], "eth1")

    def test_underlay_retries_probe_failures_without_publishing_offline(self):
        observed = {"interface": "eth1", "ipv4": "192.0.2.2"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "underlay.json"
            runtime.policy_state.save(path, observed)
            original = path.stat()
            reconciled = []
            monitor = mock.Mock()
            selector = mock.MagicMock()
            monitor.poll.return_value = None

            def wait(timeout):
                # First probe fails on startup, second fails decoding ip -j.
                if not reconciled:
                    self.assertEqual(path.stat().st_ino, original.st_ino)
                    self.assertEqual(json.loads(path.read_text()), observed)
                    self.assertAlmostEqual(timeout, 1.0)
                    return []
                raise StopIteration

            selector.select.side_effect = wait
            def reconcile(cmd, **kwargs):
                self.assertEqual(cmd, ["policy-command", "reconcile-runtime"])
                reconciled.append(json.loads(path.read_text()))

            with mock.patch.object(underlay, "observe", side_effect=[
                    subprocess.CalledProcessError(1, "ip"), ValueError("bad JSON"), None]), \
                 mock.patch.object(underlay.selectors, "DefaultSelector") as selectors_, \
                 mock.patch.object(underlay.signal, "signal"), mock.patch.object(underlay, "notify_ready") as notify, \
                 mock.patch.object(underlay.time, "monotonic", return_value=0), \
                 mock.patch.object(underlay.subprocess, "run", side_effect=reconcile):
                selectors_.return_value.__enter__.return_value = selector
                with self.assertRaises(StopIteration):
                    underlay.watch(path, "policy-command", lambda: monitor, lock_path=path.parent / ".lock")
                self.assertEqual(selector.select.call_count, 3)
                notify.assert_called_once()
            self.assertEqual(reconciled, [None])
            self.assertIsNone(json.loads(path.read_text()))

    def test_underlay_retries_failed_runtime_reconcile_until_converged(self):
        observed = {"interface": "eth0", "ipv4": "192.0.2.2"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "underlay.json"
            monitor = mock.Mock()
            monitor.poll.return_value = None
            selector = mock.MagicMock()
            attempts = 0
            timeouts = []

            def reconcile(cmd, **kwargs):
                nonlocal attempts
                self.assertEqual(cmd, ["policy-command", "reconcile-runtime"])
                self.assertTrue(kwargs.get("check"))
                attempts += 1
                if attempts == 1:
                    raise subprocess.CalledProcessError(1, cmd)
                if attempts == 2:
                    raise OSError("policy command temporarily unavailable")

            def wait(timeout):
                timeouts.append(timeout)
                if len(timeouts) <= 2:
                    self.assertAlmostEqual(timeout, 1.0)
                    return []
                raise StopIteration

            selector.select.side_effect = wait
            stderr = io.StringIO()
            with (
                mock.patch.object(underlay, "observe", return_value=observed),
                mock.patch.object(underlay.selectors, "DefaultSelector") as selectors_,
                mock.patch.object(underlay.signal, "signal"),
                mock.patch.object(underlay, "notify_ready") as notify,
                mock.patch.object(underlay.time, "monotonic", return_value=0),
                mock.patch.object(underlay.subprocess, "run", side_effect=reconcile),
                redirect_stderr(stderr),
            ):
                selectors_.return_value.__enter__.return_value = selector
                with self.assertRaises(StopIteration):
                    underlay.watch(path, "policy-command", lambda: monitor, lock_path=path.parent / ".lock")
            self.assertEqual(attempts, 3)
            notify.assert_called_once()
            self.assertEqual(json.loads(path.read_text()), observed)
            self.assertIn("Underlay runtime reconciliation failed", stderr.getvalue())

    def test_policy_lock_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_path = Path(directory) / "policy" / ".lock"
            previous_umask = os.umask(0o022)
            try:
                with runtime.policy_state.locked(lock_path):
                    self.assertEqual(lock_path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(lock_path.parent.stat().st_mode & 0o777, 0o700)
            finally:
                os.umask(previous_umask)

            lock_path.parent.chmod(0o750)
            lock_path.chmod(0o644)
            with runtime.policy_state.locked(lock_path):
                self.assertEqual(lock_path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(lock_path.parent.stat().st_mode & 0o777, 0o750)

    def test_policy_lock_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_path = Path(directory) / ".lock"
            target = lock_path.with_name("target")
            lock_path.symlink_to(target)
            with self.assertRaises(OSError) as error, runtime.policy_state.locked(lock_path):
                pass
            self.assertEqual(error.exception.errno, errno.ELOOP)
            self.assertFalse(target.exists())

    def test_policy_lock_rejects_fifo(self):
        with tempfile.TemporaryDirectory() as directory, fifo_timeout():
            lock_path = Path(directory) / ".lock"
            os.mkfifo(lock_path)
            with self.assertRaises(ValueError), runtime.policy_state.locked(lock_path):
                pass
            with os.fdopen(os.open(lock_path, os.O_RDONLY | os.O_NONBLOCK), "rb"):
                with self.assertRaises(ValueError), runtime.policy_state.locked(lock_path):
                    pass

    def test_policy_read_missing_returns_default(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "intent.json"
            default = object()
            self.assertIsNone(runtime.policy_state.read(path))
            self.assertIs(runtime.policy_state.read(path, default), default)

    def test_policy_read_follows_only_intermediate_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            generation = root / "generation-1"
            generation.mkdir()
            manifest = {"sing-box.service": {"network.json": True}}
            (generation / "activation.json").write_text(json.dumps(manifest))
            current = root / "current"
            current.symlink_to(generation, target_is_directory=True)
            self.assertEqual(runtime.policy_state.read(current / "activation.json"), manifest)

            path = root / "activation.json"
            path.symlink_to(generation / "activation.json")
            with self.assertRaises(OSError) as error:
                runtime.policy_state.read(path)
            self.assertEqual(error.exception.errno, errno.ELOOP)

    def test_policy_read_rejects_fifo_without_writer(self):
        with tempfile.TemporaryDirectory() as directory, fifo_timeout():
            path = Path(directory) / "intent.json"
            os.mkfifo(path)
            with self.assertRaisesRegex(ValueError, "regular file"):
                runtime.policy_state.read(path)

    def test_policy_read_rejects_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                runtime.policy_state.read(Path(directory))

    def test_policy_save_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy" / "intent.json"
            previous_umask = os.umask(0o000)
            try:
                runtime.policy_state.save(path, {"connected": True})
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)

                path.parent.chmod(0o750)
                os.umask(0o777)
                runtime.policy_state.save(path, {"connected": False})
            finally:
                os.umask(previous_umask)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o750)
            self.assertEqual(json.loads(path.read_text()), {"connected": False})

    def test_policy_save_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "intent.json"
            target = path.with_name("target")
            target.write_text("original")
            path.symlink_to(target)
            with self.assertRaises(ValueError):
                runtime.policy_state.save(path, {"connected": True})
            self.assertEqual(path.readlink(), target)
            self.assertEqual(target.read_text(), "original")

    def test_underlay_publishes_under_lock_and_reconciles_after_release(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "underlay.json"
            lock_path = root / ".lock"
            observed = {"interface": "eth0", "ipv4": "192.0.2.2"}
            observations = iter([None, observed])
            monitor = mock.Mock()
            events = []

            def while_locked(operation):
                def checked(*args):
                    with lock_path.open("a") as lock, self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return operation(*args)
                return checked

            def after_publish(event):
                with lock_path.open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    events.append((event, json.loads(output.read_text())))

            with (
                mock.patch.object(underlay, "observe", side_effect=while_locked(lambda: next(observations))),
                mock.patch.object(
                    underlay.policy_state, "read", side_effect=while_locked(underlay.policy_state.read)
                ) as read,
                mock.patch.object(underlay.policy_state, "save", side_effect=while_locked(underlay.policy_state.save)),
                mock.patch.object(underlay.selectors, "DefaultSelector") as selectors_,
                mock.patch.object(underlay.signal, "signal"),
                mock.patch.object(underlay.os, "read", return_value=b"route"),
                mock.patch.object(underlay, "notify_ready", side_effect=lambda: after_publish("ready")),
                mock.patch.object(underlay.subprocess, "run", side_effect=lambda cmd, check: after_publish(cmd)),
            ):
                # One route event followed by the debounce timeout.
                selectors_.return_value.__enter__.return_value.select.side_effect = [[True], [], StopIteration]
                with self.assertRaises(StopIteration):
                    underlay.watch(output, "policy-command", lambda: monitor, lock_path=lock_path)
                read.assert_any_call(output)
            reconcile = ["policy-command", "reconcile-runtime"]
            self.assertEqual(events, [("ready", None), (reconcile, None), (reconcile, observed)])

    def test_stage_inputs_filters_fragment_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            provider = root / "provider.json"
            provider.write_text("{}")
            fragments = root / "route.d"
            connections = root / "connection.d"
            for source in (fragments, connections):
                source.mkdir()
                (source / "10-valid.json").write_text("{}")
                (source / "20-valid.jsonc").write_text("// overrides\n{}")
                (source / "ignored.srs").write_bytes(b"binary")
                (source / "ignored.txt").write_text("text")
                nested = source / "nested.json"
                nested.mkdir()
                (nested / "child.json").write_text("{}")
                (source / "30-link.json").symlink_to("10-valid.json")
            args = SimpleNamespace(
                provider=provider,
                selections=None,
                fakeip_exclude=None,
                wireguard_key=None,
                wireguard_peer=None,
                fragments=fragments,
                connections=connections,
            )
            inputs = root / "inputs"
            runtime.stage_inputs(args, inputs)
            for source in (fragments, connections):
                with self.subTest(directory=source.name):
                    staged = inputs / source.name
                    self.assertEqual({path.name for path in staged.iterdir()},
                                     {"10-valid.json", "20-valid.jsonc", "30-link.json"})
                    self.assertEqual((staged / "30-link.json").readlink(), Path("10-valid.json"))
                    for name in ("10-valid.json", "20-valid.jsonc"):
                        self.assertEqual((staged / name).read_bytes(), (source / name).read_bytes())

    def test_runtime_reconciles_binding_provider_and_disconnect_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "current").mkdir()
            observed = root / "observed.json"
            bound = root / "active-underlay.json"
            intent = root / "intent.json"
            state, tunnel = "failed", "disconnected"
            operations = []
            def run(*cmd, **kwargs):
                nonlocal state, tunnel
                operations.append(cmd)
                output = b""
                if cmd[:2] == ("systemctl", "show"):
                    pid = 123 if state == "active" else 0
                    output = f"ActiveState={state}\nMainPID={pid}\nNRestarts=0\n".encode()
                elif cmd == ("systemctl", "stop", runtime.PROXY):
                    state = "inactive"
                elif cmd == ("systemctl", "start", runtime.PROXY):
                    self.assertEqual(json.loads(bound.read_text()), json.loads(observed.read_text()))
                    state = "active"
                elif cmd == ("mullvad", "disconnect"):
                    tunnel = "disconnected"
                elif cmd in (("systemctl", "start", runtime.CONNECT),
                             ("systemctl", "restart", runtime.CONNECT)):
                    tunnel = "connected"
                return subprocess.CompletedProcess(cmd, 0, output, b"")

            with mock.patch.object(runtime, "command", side_effect=run), \
                 mock.patch.object(runtime.underlay, "STATE", observed), \
                 mock.patch.object(runtime, "wait_dns", side_effect=lambda _: operations.append(("ready", runtime.DNS))), \
                 mock.patch.object(runtime.ipv6, "tunnel_state", side_effect=lambda: tunnel):
                runtime.reconcile_runtime(root)
                self.assertEqual(json.loads(intent.read_text()), {"connected": True})
                self.assertEqual(intent.stat().st_mode & 0o777, 0o600)
                self.assertEqual(state, "inactive")
                self.assertIn(("systemctl", "start", runtime.CONNECT), operations)
                self.assertNotIn(("systemctl", "restart", runtime.CONNECT), operations)
                self.assertIn(("systemctl", "reset-failed", runtime.PROXY), operations)
                first = {"interface": "eth0", "ipv4": "192.0.2.2", "gateway": "192.0.2.1"}
                runtime.policy_state.save(observed, first)
                runtime.reconcile_runtime(root)
                self.assertEqual(state, "inactive")
                provider = root / "current/provider.json"
                provider.write_text("{}")
                runtime.reconcile_runtime(root)
                self.assertEqual(state, "active")
                self.assertLess(operations.index(("systemctl", "start", runtime.DNS)),
                                operations.index(("ready", runtime.DNS)))
                self.assertLess(operations.index(("ready", runtime.DNS)),
                                operations.index(("systemctl", "start", runtime.PROXY)))
                operations.clear()
                runtime.reconcile_runtime(root)
                self.assertNotIn(("systemctl", "start", runtime.PROXY), operations)
                runtime.policy_state.save(observed, first | {"gateway": "192.0.2.3"})
                runtime.reconcile_runtime(root)
                self.assertLess(operations.index(("systemctl", "stop", runtime.PROXY)),
                                operations.index(("systemctl", "start", runtime.PROXY)))
                runtime.policy_state.save(observed, None)
                runtime.reconcile_runtime(root)
                self.assertEqual(state, "inactive")
                runtime.reconcile_runtime(root, mode="disconnect")
                operations.clear()
                for link in (first, None, first | {"interface": "wlan0"}):
                    runtime.policy_state.save(observed, link)
                    runtime.reconcile_runtime(root)
                    self.assertEqual(json.loads(intent.read_text()), {"connected": False})
                    self.assertEqual((state, tunnel, bound.exists()), ("inactive", "disconnected", False))
                self.assertNotIn(("systemctl", "start", runtime.PROXY), operations)
                self.assertNotIn(("systemctl", "start", runtime.CONNECT), operations)
                self.assertNotIn(("systemctl", "restart", runtime.CONNECT), operations)
                self.assertIn(("mullvad", "lockdown-mode", "set", "on"), operations)
                runtime.reconcile_runtime(root, mode="connect")
                self.assertEqual(json.loads(intent.read_text()), {"connected": True})
                self.assertEqual((state, tunnel), ("active", "connected"))
                self.assertIn(("systemctl", "restart", runtime.CONNECT), operations)
                operations.clear()
                runtime.reconcile_runtime(root, reconnect=True)
                self.assertIn(("systemctl", "restart", runtime.CONNECT), operations)
                provider.unlink()
                runtime.reconcile_runtime(root)
                self.assertEqual((state, bound.exists()), ("inactive", False))

    def test_check_and_family_retry_prepare_without_the_activation_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            policy = root / "policy.json"
            policy.write_text("{}")
            args = SimpleNamespace(root=root, policy=policy, action="check", mode=None)
            modes = []
            def validate(args, stage):
                modes.append(args.ipv4_only)
                if args.action == "check":
                    self.assertFalse((root / ".lock").exists())
                else:
                    with (root / ".lock").open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        runtime.policy_state.save(root / "ipv6-state.json", {"ipv4_only": True})

            def activate(args, stage, consumers):
                self.assertTrue(args.ipv4_only)
                with (root / ".lock").open("a") as lock, self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                runtime.publish(root, stage)

            with mock.patch.object(runtime, "parse_arguments", return_value=args), \
                 mock.patch.object(runtime, "validate_candidate", side_effect=validate), \
                 mock.patch.object(runtime, "activate", side_effect=activate) as activate_, \
                 mock.patch.object(runtime, "show_policy"):
                self.assertEqual(runtime.main(), 0)
                args.action = "apply"
                self.assertEqual(runtime.main(), 0)
                activate_.assert_called_once()
            self.assertEqual(modes, [False, False, True])
            self.assertEqual(list(root.glob("generation-*")), [(root / "current").resolve()])

    def test_concurrent_generation_change_retries_validation_without_overwriting_newer_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            policy = root / "policy.json"
            policy.write_text("{}")
            initial = root / "generation-initial"
            initial.mkdir()
            runtime.publish(root, initial)
            args = SimpleNamespace(root=root, policy=policy, action="apply", mode=None)
            validations = []

            def validate_once_raced(_args, stage):
                validations.append(stage)
                if len(validations) == 1:
                    with runtime.policy_state.locked(root / ".lock"):
                        concurrent = root / "generation-concurrent"
                        concurrent.mkdir()
                        runtime.publish(root, concurrent)
                        os.rmdir(initial)

            def activate_new(_args, stage, _consumers):
                previous = (root / "current").resolve(strict=True)
                self.assertEqual(previous.name, "generation-concurrent")
                runtime.publish(root, stage)
                return previous

            with (
                mock.patch.object(runtime, "parse_arguments", return_value=args),
                mock.patch.object(runtime, "validate_candidate", side_effect=validate_once_raced),
                mock.patch.object(runtime, "activate", side_effect=activate_new) as activate_,
                mock.patch.object(runtime, "show_policy"),
            ):
                self.assertEqual(runtime.main(), 0)
                activate_.assert_called_once()
            self.assertEqual(len(validations), 2)
            self.assertFalse(validations[0].exists())
            self.assertEqual(list(root.glob("generation-*")), [(root / "current").resolve()])

            race_counter = count(1)

            def validate_always_raced(_args, _stage):
                with runtime.policy_state.locked(root / ".lock"):
                    previous = (root / "current").resolve(strict=True)
                    concurrent = root / f"generation-raced-{next(race_counter)}"
                    concurrent.mkdir()
                    runtime.publish(root, concurrent)
                    os.rmdir(previous)

            stderr = io.StringIO()
            with (
                mock.patch.object(runtime, "parse_arguments", return_value=args),
                mock.patch.object(runtime, "validate_candidate", side_effect=validate_always_raced),
                mock.patch.object(runtime, "activate") as activate_never,
                redirect_stderr(stderr),
            ):
                self.assertEqual(runtime.main(), 1)
                activate_never.assert_not_called()
            self.assertIn("active policy generation changed during validation", stderr.getvalue())
            active = (root / "current").resolve(strict=True)
            self.assertTrue(active.name.startswith("generation-raced-"))
            self.assertEqual(list(root.glob("generation-*")), [active])

    def test_native_binary_connection_rules_and_jsonc_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, binary = root / "ips.jsonc", root / "ips.srs"
            rule = {"ip_cidr": ["192.0.2.0/24"]}
            document = {"version": 3, "rules": [rule]}
            source.write_text(json.dumps(document))
            subprocess.run(["sing-box", "rule-set", "compile", str(source), "-o", str(binary)], check=True)
            source.write_text('// local overrides\n{"version":3, "rules": [' + json.dumps(rule) + ',],}')
            local = {"type": "local", "tag": "geo", "path": str(binary)}
            policy = {"connectionFragments": {"40-ip.json": {"rule_set": [
                local, {"type": "local", "tag": "source", "format": "source", "path": str(source)}]}}}
            self.assertEqual(compiler.compile_policy(policy)["connection_route"]["rule_set"], [
                local | {"format": "binary"}, {"type": "inline", "tag": "source", "rules": [rule]}])
            binary.write_bytes(b"invalid SRS")
            with self.assertRaises(subprocess.CalledProcessError):
                compiler.compile_policy(policy)
            with self.assertRaisesRegex(ValueError, "inline or local"):
                compiler.compile_policy({"routeFragments": {"10-domain.json": {"rule_set": [
                    {"type": "remote", "tag": "example"}]}}})

    def test_route_directory_replacement_and_ruleset_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ruleset = root / "domains.json"
            ruleset.write_text(json.dumps({"version": 3, "rules": [{"domain_suffix": "example.com"}]}))
            fragments = root / "route.d"
            fragments.mkdir()
            policy = {"routeFragments": {
                "00-defaults.json": {"final": "proxy"},
                "20-private.json": {"rules": [{"domain_suffix": "home.arpa", "outbound": "private"}]},
                "80-rules.json": {"rule_set": [{"type": "local", "tag": "local", "path": str(ruleset)}],
                                  "rules": [{"rule_set": "local", "outbound": "direct"}]},
            }}
            (fragments / "05-first.json").write_text(json.dumps({"rules": [{"domain": "host.home.arpa", "outbound": "direct"}]}))
            (fragments / "20-private.json").write_text('{"rules": []}')
            (fragments / "99-final.json").write_text('{"final": "direct"}')
            connections = root / "connection.d"
            connections.mkdir()
            (connections / "03-ip.jsonc").write_text('{ // TCP policy\n "rules": [{"ip_cidr": "198.18.0.0/15", "port": 443, "outbound": "node-a"},], }')
            (connections / "98-final.jsonc").write_text('{"final": "node-a"}')
            model = compiler.compile_policy(policy, fragments, connections)
            self.assertEqual([r["outbound"] for r in model["connection_route"]["rules"]], ["node-a", "direct", "direct"])
            self.assertEqual(model["connection_route"]["final"], "direct")
            (connections / "98-final.jsonc").rename(connections / "99-z-final.jsonc")
            self.assertEqual(compiler.compile_policy(policy, fragments, connections)["connection_route"]["final"], "node-a")
            self.assertEqual([r["outbound"] for r in model["route"]["rules"]], ["direct", "direct"])
            self.assertEqual(model["route"]["final"], "direct")
            self.assertEqual([f["file"] for f in model["summary"]["files"]],
                             ["00-defaults.json", "05-first.json", "20-private.json", "80-rules.json", "99-final.json"])
            self.assertEqual(model["summary"]["rules"][0]["rule"], "05-first.json/rules/0")
            ruleset.write_text(json.dumps({"version": 3, "rules": [{"domain": "changed.example"}]}))
            self.assertEqual(model["route"]["rule_set"][0]["rules"], [{"domain_suffix": ["example.com"]}])
            changed = compiler.compile_policy(policy, fragments, connections)
            self.assertEqual(changed["route"]["rule_set"][0]["rules"], [{"domain": ["changed.example"]}])
            self.assertNotEqual(model["dns_generation"], changed["dns_generation"])

    def test_lockdown_prepare_allows_schema_migrations_and_repairs_corrupt_seed(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "site-network"
            lockdown.prepare(state)
            expected_pub = subprocess.run(
                ["wg", "pubkey"],
                input=(state / "client.key").read_text(),
                text=True,
                check=True,
                capture_output=True,
            ).stdout
            self.assertEqual((state / "client.pub").read_text(), expected_pub)
            settings_path = state / "mullvad/settings.json"
            seeded = json.loads(settings_path.read_text())
            self.assertEqual(seeded["lockdown_mode"], True)
            self.assertEqual(seeded["allow_lan"], False)

            migrated = {"settings_version": 99, "lockdown_mode": True, "allow_lan": False, "extra_field": "kept"}
            settings_path.write_text(json.dumps(migrated))
            lockdown.prepare(state)
            self.assertEqual(json.loads(settings_path.read_text()), migrated)

            settings_path.write_text("{corrupt-json")
            lockdown.prepare(state)
            self.assertEqual(json.loads(settings_path.read_text())["lockdown_mode"], True)

    def test_lockdown_rules_follow_family_changes_and_release_owned_priorities(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        rules = {family: {1000: ("lookup", "local")} for family in ("-4", "-6")}

        def ip(command):
            _, family, *args = command
            if args == ["-j", "rule", "show"]:
                return SimpleNamespace(stdout=json.dumps([{"priority": p} for p in rules[family]]))
            _, operation, _, priority, *selector = args
            if operation == "add":
                self.assertNotIn(priority, rules[family])
                rules[family][priority] = tuple(selector)
            else:
                self.assertEqual(operation, "del")
                if selector:
                    self.assertEqual(tuple(selector), rules[family][priority])
                del rules[family][priority]

        self.enterContext(mock.patch.object(lockdown, "run", side_effect=ip))
        family = self.enterContext(mock.patch.object(lockdown.ipv6, "mode"))
        capture = {100: ("fwmark", lockdown.TUNNEL_TABLE, "lookup", "main"), 101: ("lookup", lockdown.TUNNEL_TABLE)}
        underlay6 = {99: ("lookup", "main", "suppress_prefixlength", "0"), 100: capture[100], 101: ("unreachable",)}
        external = {1000: ("lookup", "local")}
        for target, expected in (("on", capture), ("underlay", underlay6), ("off", {}),
                                 ("underlay", underlay6), ("on", capture)):
            family.return_value = target
            lockdown.routing(root)
            self.assertEqual(rules, {"-4": external | capture, "-6": external | expected})
        lockdown.remove(root)
        lockdown.remove(root)
        self.assertEqual(rules, {"-4": external, "-6": external})
        rules["-6"][99] = ("lookup", "123")
        with self.assertRaisesRegex(ValueError, "belongs to another service"):
            lockdown.routing(root)
        self.assertEqual(rules, {"-4": external, "-6": external | {99: ("lookup", "123")}})

    def test_run_excluded_recognizes_cgroup_v1_and_v2(self):
        self.assertTrue(run_excluded.excluded("5:net_cls:/mullvad-exclusions\n0::/user.slice\n"))
        self.assertTrue(run_excluded.excluded("0::/mullvad-exclusions\n"))
        self.assertTrue(run_excluded.excluded("0::/system.slice/mullvad-exclusions\n"))
        self.assertFalse(run_excluded.excluded("0::/system.slice/sing-box.service\n"))
        self.assertFalse(run_excluded.excluded("5:net_cls:/\n0::/\n"))

    def test_ipv6_multiline_tunnel_json(self):
        self.assertEqual(ipv6_mod.parse_tunnel_json('{"state":"connected"}'), {"state": "connected"})
        self.assertEqual(
            ipv6_mod.parse_tunnel_json('Warning: custom relay\n{\n  "state": "connected",\n  "details": {}\n}\n'),
            {"state": "connected", "details": {}},
        )
        self.assertIsNone(ipv6_mod.parse_tunnel_json("unavailable"))

    def test_dnsdist_separates_listeners_and_deduplicates_by_egress(self):
        dns_policy = load_script("network/dns_policy.py")
        config = {
            "groups": {
                name: {
                    "upstreams": [
                        {"protocol": "tls", "address": "192.0.2.1", "port": 853, "serverName": "dns.test"},
                        {"protocol": "https", "address": "192.0.2.2", "port": 443, "serverName": "dns.test"},
                    ]
                }
                for name in ("cn", "global")
            },
            "routeFragments": {"00-defaults.json": {"final": "proxy"}},
        }
        model = compiler.compile_policy(config, include_connections=False)
        plan = dns_policy.plan_resolvers(config)
        rendered = dns_policy.render_dnsdist(config, model, plan)
        self.assertEqual(set(plan["listeners"]), {("127.0.0.1", 5300), ("127.0.0.1", 5301),
                                                   ("127.0.0.1", 5302), ("::1", 5300), ("::1", 5302)})
        self.assertNotIn("fakeip-alloc", rendered)
        self.assertNotIn("controlSocket", rendered)
        self.assertEqual([leg["options"]["order"] for leg in plan["groups"][0]["legs"]], [1, 2])
        self.assertEqual(plan["aliases"], {"cn": "cn", "global": "cn"})

        tunneled_plan = dns_policy.plan_resolvers(config | {"tunnelGroups": ["global"]})
        self.assertEqual(tunneled_plan["aliases"], {"cn": "cn", "global": "global"})
        self.assertEqual({t["outbound"] for t in tunneled_plan["transports"]}, {"proxy"})
        self.assertEqual(len(tunneled_plan["transports"]), 2)

        config.update(fakeIP=True, controlPort=5309, controlKeyFile="/run/test/control.key",
                      ingressIPv4="169.254.53.53", ingressIPv6="fd53:53:53::53")
        listeners = dns_policy.plan_resolvers(config)["listeners"]
        self.assertIn(("169.254.53.53", 53), listeners)
        self.assertIn(("fd53:53:53::53", 53), listeners)
        plan = dns_policy.plan_resolvers(config, ipv4_only=True)
        self.assertEqual(set(plan["listeners"]), {("127.0.0.1", 5300), ("127.0.0.1", 5301),
                                                  ("127.0.0.1", 5302), ("169.254.53.53", 53)})
        rendered = dns_policy.render_dnsdist(config, model, plan, ipv4_only=True)
        self.assertIn("127.0.0.1:5303", rendered)
        self.assertIn("127.0.0.1:5309", rendered)
        self.assertNotIn("fd53:53:53::53", rendered)
        for key in ("bootstrapPort", "clientPort", "allocPort", "controlPort"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                dns_policy.plan_resolvers(config | {key: 5300})
        for invalid in ({"domain": "invalid"}, {"domain_suffix": ["BAD"]}, {"rule_set": ["internal"]}):
            with self.assertRaises(ValueError):
                dns_policy.fakeip_exclusions(invalid)

    def test_dnsdist_one_resolver_required_after_family_filter(self):
        one = {"protocol": "tls", "address": "192.0.2.1", "port": 853, "serverName": "resolver.test"}
        six = one | {"address": "2001:db8::1"}
        config = {"groups": {"global": {"upstreams": [six, one]}, "cn": {"upstreams": [one]}}}
        plan = runtime.compiler.plan_resolvers(config, ipv4_only=True)
        self.assertEqual(len(plan["groups"]), 1)
        self.assertEqual(plan["groups"][0]["legs"][0]["options"]["order"], 1)
        config["groups"]["global"]["upstreams"] = [six]
        self.assertEqual(len(runtime.compiler.plan_resolvers(config)["groups"]), 2)
        with self.assertRaisesRegex(ValueError, "global"):
            runtime.compiler.plan_resolvers(config, ipv4_only=True)

    def test_excluded_dns_endpoints_preserve_tls_identity(self):
        exclude = load_script("network/exclude.py")
        catalog = tomllib.loads((ROOT / "data/network/dns-upstreams.toml").read_text())
        known = catalog["direct"] + catalog["proxy"]
        for server in known:
            url = f"{server['protocol']}://{server['address']}"
            self.assertEqual(exclude.parse_server(url, known), server)
        self.assertEqual(exclude.parse_server("https://resolver.test:10443/custom", known),
                         {"protocol": "https", "serverName": "resolver.test", "port": 10443, "path": "/custom"})
        self.assertEqual(exclude.parse_server("tls://[2001:db8::1]:8853", known)["serverName"], "2001:db8::1")
        for value, protocol, port in (("192.0.2.1", "udp", 53), ("udp://192.0.2.1:5053", "udp", 5053),
                                      ("tcp://[2001:db8::2]", "tcp", 53)):
            parsed = exclude.parse_server(value, known)
            self.assertEqual((parsed["protocol"], parsed["port"]), (protocol, port))
        for value in ("", "http://resolver.test", "tls://host:0", "tcp://invalid", "tls://user@host"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                exclude.parse_server(value, known)

    def test_boot_credentials_stay_private_stable_and_use_external_override(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(runtime.os, "fchown") as fchown, \
             mock.patch.object(runtime.os, "chown") as chown:
            root = Path(directory)
            key = root / "dnsdist-control.key"
            secret = root / "clash-secret"
            source = root / "external"
            runtime.ensure_credentials(root, 555, None)
            self.assertFalse(secret.exists())
            initial = key.read_text().strip()
            self.assertEqual(len(base64.b64decode(initial, validate=True)), 32)
            runtime.ensure_credentials(root, 555, source)
            generated = secret.read_text().strip()
            self.assertEqual(len(base64.urlsafe_b64decode(generated + "=")), 32)
            source.write_text("  \n")
            runtime.ensure_credentials(root, 555, source)
            self.assertEqual(secret.read_text().strip(), generated)
            source.write_text("synthetic-token\n")
            runtime.ensure_credentials(root, 555, source)
            self.assertEqual(key.read_text().strip(), initial)
            self.assertEqual(secret.read_text(), source.read_text())
            self.assertEqual(key.stat().st_mode & 0o777, 0o640)
            self.assertEqual(secret.stat().st_mode & 0o777, 0o640)
            self.assertTrue(fchown.called)
            self.assertTrue(all(call.args[1:] == (0, 555) for call in fchown.call_args_list))
            chown.assert_any_call(key, 0, 555)

    def test_ipv4_only_preserves_targeted_resolution_and_client_split(self):
        base = {"_fakeIP": True, "dns": {"servers": []}, "outbounds": [], "route": {
                    "rules": [{"inbound": ["alloc-in"], "action": "hijack-dns"}]},
                "endpoints": [{"tag": "transparent"}],
                "inbounds": [{"tag": "alloc-in"}, {"tag": "mixed"}, {"tag": "mixed-v6", "listen": "::1"}]}
        policy = {"connectionFragments": {"resolve.json": {"rules": [
            {"action": "resolve", "server": "dns-policy", "port": 853}]}}}
        config = renderer.address_family(runtime.assembler.assemble(base, policy, ipv4_only=True))
        self.assertEqual(config["dns"]["final"], "dns-policy")
        self.assertEqual(config["dns"]["rules"], [
            {"inbound": ["alloc-in"], "action": "route", "server": "dns-fakeip", "query_type": ["A", "AAAA"]},
            {"inbound": ["transparent", "mixed"], "action": "route", "server": "dns-client"},
        ])
        self.assertEqual(config["route"]["rules"], [
            {"ip_version": 6, "action": "reject", "method": "default"},
            {"inbound": ["alloc-in"], "action": "hijack-dns"},
            {"action": "resolve", "server": "dns-policy", "port": 853, "strategy": "ipv4_only"},
        ])
        base["_fakeIP"] = False
        base["route"]["rules"] = []
        config = renderer.address_family(runtime.assembler.assemble(base, {}, ipv4_only=True))
        self.assertFalse(any(rule["action"] == "resolve" for rule in config["route"]["rules"]))
        self.assertEqual([rule["server"] for rule in config["dns"]["rules"]], ["dns-client"])

    def test_remote_rule_set_checker_validates_compilation_and_reports_broken_sources(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        checker = load_script("network/check_rule_sets.py")
        self.assertEqual(
            checker.resolve_check_url("https://cdn.jsdelivr.net/gh/owner/repo@release/rules/docker.conf"),
            "https://raw.githubusercontent.com/owner/repo/release/rules/docker.conf",
        )
        self.assertEqual(
            checker.resolve_check_url("https://fastly.jsdelivr.net/gh/owner/repo/rules/pcdn.json"),
            "https://raw.githubusercontent.com/owner/repo/HEAD/rules/pcdn.json",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_json = json.dumps(
                {
                    "version": 3,
                    "rules": [{"domain_suffix": ["example.com"], "domain_regex": ["^api-[0-9]+\\.example\\.com$"]}],
                }
            ).encode()
            src_file = root / "sample.json"
            srs_file = root / "sample.srs"
            src_file.write_bytes(source_json)
            subprocess.run(["sing-box", "rule-set", "compile", str(src_file), "--output", str(srs_file)], check=True)
            payloads = {
                "/domain.srs": (200, srs_file.read_bytes()),
                "/domain.json": (200, source_json),
                "/domain.list": (200, b"# sample\nDOMAIN-SUFFIX,example.com\n"),
                "/ip.list": (200, b"IP-CIDR,198.51.100.0/24\n"),
                "/corrupt.srs": (200, b"not-a-valid-srs-binary"),
                "/html.list": (200, b"<!doctype html><html><body>not a rule list</body></html>"),
            }

            counts = {}
            lock = threading.Lock()

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    with lock:
                        hit = counts.get(self.path, 0) + 1
                        counts[self.path] = hit
                    if self.path == "/flaky.list":
                        code, body = (403, b"Forbidden") if hit == 1 else (200, b"DOMAIN-SUFFIX,flaky.example.com\n")
                    else:
                        code, body = payloads.get(self.path, (404, b"Not Found"))
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                valid_catalog = {
                    "rule_set_defaults": {"type": "remote", "format": "binary"},
                    "rules": [
                        {"scope": "domain", "rule_set": ["bin-set", "src-set"], "action": "route", "outbound": "proxy"},
                        {"scope": "connection", "rule_set": ["ip-set"], "action": "route", "outbound": "direct"},
                    ],
                    "rule_sets": {
                        "bin-set": {
                            "url": f"{base}/domain.srs",
                            "shadowrocket": [f"RULE-SET,{base}/flaky.list"],
                        },
                        "src-set": {
                            "url": f"{base}/domain.json",
                            "format": "source",
                            "shadowrocket": [f"RULE-SET,{base}/domain.list"],
                        },
                        "ip-set": {
                            "url": f"{base}/domain.srs",
                            "shadowrocket": [f"RULE-SET,{base}/ip.list"],
                        },
                    },
                }
                passed = checker.check_catalog(valid_catalog, timeout=10, retry_delays=(0.05,))
                self.assertEqual(passed["failures"], [])
                self.assertEqual(passed["checked_targets"], 6)
                self.assertEqual(counts["/domain.srs"], 1)
                self.assertGreaterEqual(counts["/flaky.list"], 2)

                broken_catalog = {
                    "rule_set_defaults": {"type": "remote", "format": "binary"},
                    "rules": [
                        {"scope": "domain", "rule_set": ["missing-set", "corrupt-set"], "action": "reject"},
                    ],
                    "rule_sets": {
                        "missing-set": {
                            "url": f"{base}/missing.srs",
                            "shadowrocket": [f"RULE-SET,{base}/html.list"],
                        },
                        "corrupt-set": {
                            "url": f"{base}/corrupt.srs",
                            "shadowrocket": [],
                        },
                    },
                }
                failed = checker.check_catalog(broken_catalog, timeout=10, retry_delays=(0.05,))
                by_pair = {(item["tag"], item["client"]): item["error"] for item in failed["failures"]}
                self.assertIn("404", by_pair[("missing-set", "sing-box")])
                self.assertIn("HTML", by_pair[("missing-set", "shadowrocket")])
                self.assertIn("decompile failed", by_pair[("corrupt-set", "sing-box")])
            finally:
                server.shutdown()
                server.server_close()


@contextmanager
def nft_kernel():
    """Keep one isolated LKL ruleset across nftables transactions and inspections."""
    server = """
import json
import sys
from nftables import Nftables

nft = Nftables()
for line in sys.stdin:
    as_json, command = json.loads(line)
    nft.set_json_output(as_json)
    print(json.dumps(nft.cmd(command)), flush=True)
"""
    with subprocess.Popen(["network-test-nft", "-c", server], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as process:
        def run(*args, data=None, check=True):
            command = data if data is not None else " ".join(arg for arg in args if arg != "-j")
            print(json.dumps(("-j" in args, command)), file=process.stdin, flush=True)
            code, stdout, stderr = json.loads(process.stdout.readline())
            result = subprocess.CompletedProcess(("nft", *args), code, stdout, stderr)
            if check:
                result.check_returncode()
            return result

        yield run


class BootVeto(unittest.TestCase):
    def test_closed_lock_and_protect_rulesets_compile_and_persist_in_lkl_kernel(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        nft = self.enterContext(nft_kernel())

        def chain_policies():
            table = json.loads(nft("-j", "list", "table", "inet", boot_veto.TABLE).stdout)["nftables"]
            return {
                chain["name"]: (chain["hook"], chain["prio"], chain["policy"])
                for item in table
                if (chain := item.get("chain")) and "hook" in chain
            }

        for mode, tailscale, expected_policy in (
            ("closed", False, "drop"),
            ("lock", False, "drop"),
            ("lock", True, "drop"),
            ("protect", True, "accept"),
            ("closed", True, "drop"),
        ):
            with self.subTest(mode=mode, tailscale=tailscale):
                ruleset = boot_veto.apply(
                    root,
                    mode,
                    tailscale=tailscale,
                    tailscale_interface="tailscale0",
                    runner=nft,
                )
                self.assertEqual(boot_veto.current_mode(root), mode)
                nft_file = root / "veto-state.nft"
                json_file = root / "veto-state.json"
                self.assertEqual(nft_file.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json_file.stat().st_mode & 0o777, 0o600)
                self.assertEqual(nft_file.read_text(), ruleset)
                self.assertEqual(
                    chain_policies(),
                    {
                        "input": ("input", 5, expected_policy),
                        "output": ("output", 5, expected_policy),
                        "forward": ("forward", 5, expected_policy),
                    },
                )
                listed = nft("list", "table", "inet", boot_veto.TABLE).stdout
                if mode in {"closed", "lock"}:
                    self.assertIn("nd-neighbor-solicit", listed)
                    self.assertIn("mld2-listener-report", listed)
                if mode == "closed":
                    self.assertNotIn("wg0-mullvad", listed)
                if mode == "lock":
                    self.assertIn("0x00080000", listed)
                    self.assertIn("0x6d6f6c65", listed)
                    self.assertIn("0x6c6f636c", listed)
                    self.assertIn("0x00000f41", listed)
                    self.assertIn("wg0-mullvad", listed)
                    self.assertIn("10.67.0.1", listed)
                    self.assertEqual("tailscale0" in listed, tailscale)

        # Simulate nftables.service reload loading static Closed, then ExecReload re-applying veto-state.nft.
        boot_veto.apply(root, "protect", tailscale=True, runner=nft)
        static_closed = boot_veto.render_ruleset("closed")
        nft("-f", "-", data=static_closed)
        self.assertEqual(chain_policies()["output"][2], "drop")
        nft("-f", "-", data=(root / "veto-state.nft").read_text())
        self.assertEqual(chain_policies()["output"][2], "accept")

        # ExecStopPost downgrades Protect -> Lock, while preserving Closed during family transitions.
        self.assertTrue(boot_veto.downgrade_from_protect(root, tailscale=True, runner=nft))
        self.assertEqual(boot_veto.current_mode(root), "lock")
        self.assertEqual(chain_policies()["output"][2], "drop")
        self.assertFalse(boot_veto.downgrade_from_protect(root, tailscale=True, runner=nft))
        boot_veto.apply(root, "closed", tailscale=True, runner=nft)
        self.assertFalse(boot_veto.downgrade_from_protect(root, tailscale=True, runner=nft))
        self.assertEqual(boot_veto.current_mode(root), "closed")

    def test_dns_wire_probe_and_reconcile_gate_protect_entry(self):
        import struct

        txid, query = boot_veto.build_dns_query("cloudflare.com", txid=0x4242)
        question = query[12:]
        answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + socket.inet_aton("1.1.1.1")
        valid_reply = struct.pack("!HHHHHH", txid, 0x8180, 1, 1, 0, 0) + question + answer
        self.assertTrue(boot_veto.validate_dns_reply(valid_reply, txid))
        self.assertFalse(boot_veto.validate_dns_reply(valid_reply, txid ^ 1))
        servfail = struct.pack("!HHHHHH", txid, 0x8182, 1, 1, 0, 0) + question + answer
        self.assertFalse(boot_veto.validate_dns_reply(servfail, txid))
        empty_noerror = struct.pack("!HHHHHH", txid, 0x8180, 1, 0, 0, 0) + question
        self.assertFalse(boot_veto.validate_dns_reply(empty_noerror, txid))

        # Verify real loopback UDP and TCP fallback probes against ephemeral sockets.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp_srv, \
             socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp_srv:
            udp_srv.bind(("127.0.0.1", 0))
            port = udp_srv.getsockname()[1]
            tcp_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            tcp_srv.bind(("127.0.0.1", port))
            tcp_srv.listen(2)
            truncate_udp = False
            stop = threading.Event()

            def udp_worker():
                udp_srv.settimeout(0.1)
                while not stop.is_set():
                    try:
                        req, peer = udp_srv.recvfrom(512)
                    except OSError:
                        continue
                    qid = struct.unpack("!H", req[:2])[0]
                    qbody = req[12:]
                    flags = 0x8380 if truncate_udp else 0x8180
                    resp = struct.pack("!HHHHHH", qid, flags, 1, 0 if truncate_udp else 1, 0, 0) + qbody
                    if not truncate_udp:
                        resp += b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 30, 4) + socket.inet_aton("104.16.132.229")
                    udp_srv.sendto(resp, peer)

            def tcp_worker():
                tcp_srv.settimeout(0.1)
                while not stop.is_set():
                    try:
                        conn, _ = tcp_srv.accept()
                    except OSError:
                        continue
                    with conn:
                        (size,) = struct.unpack("!H", conn.recv(2))
                        req = conn.recv(size)
                        qid = struct.unpack("!H", req[:2])[0]
                        qbody = req[12:]
                        resp = (
                            struct.pack("!HHHHHH", qid, 0x8180, 1, 1, 0, 0)
                            + qbody
                            + b"\xc0\x0c"
                            + struct.pack("!HHIH", 1, 1, 30, 4)
                            + socket.inet_aton("104.16.132.229")
                        )
                        conn.sendall(struct.pack("!H", len(resp)) + resp)

            threads = [threading.Thread(target=fn, daemon=True) for fn in (udp_worker, tcp_worker)]
            for thread in threads:
                thread.start()
            try:
                self.assertTrue(boot_veto.probe_dns_once("127.0.0.1", port, "cloudflare.com", timeout=1.0))
                truncate_udp = True
                self.assertTrue(boot_veto.probe_dns_once("127.0.0.1", port, "cloudflare.com", timeout=1.0))
            finally:
                stop.set()
                for thread in threads:
                    thread.join(timeout=2)

            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
            nft = self.enterContext(nft_kernel())
            underlay_path = root / "underlay.json"
            (root / "current").mkdir()
            (root / "current/provider.json").write_text("{}")
            boot_veto.policy_state.save(underlay_path, {"interface": "eth0", "ipv4": "192.0.2.2"})
            units = {u: "active" for u in boot_veto.CRITICAL_UNITS}
            tunnel = "connected"
            probe_ok = False

            def reconcile(require_protect=False):
                return boot_veto.reconcile(
                    root,
                    tailscale=True,
                    underlay_path=underlay_path,
                    require_protect=require_protect,
                    timeout=0.05,
                    poll_interval=0.01,
                    runner=nft,
                    unit_state_fn=lambda u: units[u],
                    tunnel_state_fn=lambda: tunnel,
                    probe_fn=lambda _domain, _timeout: probe_ok,
                )

            # Probe failing keeps Lock (and raises when require_protect=True).
            self.assertEqual(reconcile(), "lock")
            self.assertEqual(boot_veto.current_mode(root), "lock")
            with self.assertRaises(RuntimeError):
                reconcile(require_protect=True)

            # Probe passing, tunnel connected, and all units active enters Protect.
            probe_ok = True
            self.assertEqual(reconcile(require_protect=True), "protect")
            self.assertEqual(boot_veto.current_mode(root), "protect")

            # Any missing precondition drops back to Lock.
            tunnel = "connecting"
            self.assertEqual(reconcile(), "lock")
            tunnel = "connected"
            units["site-dns.service"] = "inactive"
            self.assertEqual(reconcile(), "lock")
            units["site-dns.service"] = "active"
            boot_veto.policy_state.save(root / "intent.json", {"connected": False})
            self.assertEqual(reconcile(), "lock")


class IPv6Transition(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ipv6_mod.policy_state.save(self.root / "ipv6-state.json", {"ipv4_only": True, "phase": "ready"})
        self.enterContext(mock.patch.object(ipv6_mod, "active", side_effect=lambda unit: unit == "tailscaled.service"))
        self.wait_tunnel = self.enterContext(mock.patch.object(ipv6_mod, "wait_tunnel"))
        self.run = self.enterContext(mock.patch.object(ipv6_mod, "run"))
        self.clock = self.enterContext(mock.patch.object(ipv6_mod, "time"))
        self.clock.monotonic.side_effect = lambda: self.clock.sleep.call_count * 0.25

    def test_on_waits_for_running_tailscale_and_both_route_families(self):
        self.enterContext(mock.patch.object(ipv6_mod, "configure_family"))
        self.enterContext(mock.patch.object(ipv6_mod, "interfaces"))
        self.enterContext(mock.patch.object(ipv6_mod, "guard"))
        def transition(target, backend, addresses):
            service = []
            self.clock.sleep.reset_mock()
            self.wait_tunnel.reset_mock()

            def run(*command, **kwargs):
                elapsed = self.clock.monotonic()
                if command[0] == "systemctl":
                    service.append(command[1])
                    return
                if command[0] == "tailscale":
                    state = "Starting" if addresses and service and elapsed < 0.25 else backend
                    return SimpleNamespace(stdout=json.dumps({"BackendState": state, "TailscaleIPs": addresses}))
                self.assertEqual(command[0], "ip")
                present = elapsed >= (0.75 if command[1] == "-6" else 0.5)
                return SimpleNamespace(stdout="dev tailscale0" if present and addresses else "")

            self.run.side_effect = run
            ipv6_mod.transition(self.root, target, lambda: None, lambda: True, tailscale=True)
            self.assertEqual(service, ["stop", "start"])

        ipv4 = ["100.64.0.1"]
        dual = [*ipv4, "fd7a:115c:a1e0::1"]
        for target, backend, addresses, ready_at in (
            ("on", "Running", dual, 0.75), ("underlay", "Running", dual, 0.5),
            ("on", "Running", ipv4, 0.5), ("on", "NeedsLogin", [], 0),
        ):
            with self.subTest(target=target, backend=backend, addresses=addresses):
                transition(target, backend, addresses)
                self.assertEqual(self.clock.monotonic(), ready_at)
                self.wait_tunnel.assert_called_once_with()
                self.assertEqual((ipv6_mod.mode(self.root), ipv6_mod.state(self.root)["phase"]), (target, "ready"))

    def test_reconnection_timeout_keeps_the_rollback_family_guarded(self):
        with mock.patch.object(ipv6_mod, "guard") as guard, mock.patch.object(ipv6_mod, "configure_family"), \
             mock.patch.object(ipv6_mod, "tailscale_status", return_value=None), \
             mock.patch.object(ipv6_mod, "tailscale_routed", return_value=True), \
             self.assertRaisesRegex(RuntimeError, "Tailscale did not finish reconnecting"):
            ipv6_mod.transition(self.root, "on", lambda: None, lambda: True, tailscale=True)
        self.assertEqual(self.clock.monotonic(), 30)
        guard.assert_called_with("off", allow_loopback=False)
        state = ipv6_mod.state(self.root)
        self.assertEqual((state["phase"], state["failed_step"]), ("incomplete", "waiting for Tailscale"))

    def test_boot_mode_hotplug_transitions_and_guarded_underlay_rollback(self):
        sysctl, net = self.root / "sysctl", self.root / "net"
        def link(name, value, *, physical=False):
            (sysctl / name).mkdir(parents=True)
            (sysctl / name / "disable_ipv6").write_text(value)
            if physical:
                (net / name / "device").mkdir(parents=True)

        link("all", "1")
        link("default", "1")
        link("lo", "1")
        link("eth0", "1", physical=True)
        link("tailscale0", "0")
        self.enterContext(mock.patch.object(ipv6_mod, "NET", net))
        self.enterContext(mock.patch.object(ipv6_mod, "SYSCTL", sysctl))
        connected = ["eth0", "tailscale0"]
        self.enterContext(mock.patch.object(ipv6_mod, "devices", return_value=connected))
        self.enterContext(mock.patch.object(ipv6_mod.underlay, "STATE", self.root / "underlay.json"))
        observe = self.enterContext(mock.patch.object(ipv6_mod.underlay, "observe", return_value=None))
        dad = self.enterContext(mock.patch.object(ipv6_mod, "wait_dad"))
        config = self.enterContext(mock.patch.object(ipv6_mod, "configuration", return_value={"enable": True}))
        nft = self.enterContext(nft_kernel())
        reapplied = []

        def run(*command, **kwargs):
            if command[0] == "nft":
                return nft(*command[1:], **kwargs)
            if command[:3] == ("nmcli", "device", "reapply"):
                reapplied.append(command[-1])
            if command[:2] == ("systemctl", "show"):
                return SimpleNamespace(stdout="inactive" if command[-1] == "sing-box.service" else "active")
            if command[0] == "mullvad":
                return SimpleNamespace(stdout='{"state":"disconnected"}')
            return SimpleNamespace(stdout="", returncode=0)

        def apply_policy():
            ipv6_mod.policy_state.save(self.root / "current/ipv6-mode.json", {"ipv4_only": ipv6_mod.ipv4_only(self.root)})
            return False

        def status():
            with redirect_stdout(io.StringIO()):
                return ipv6_mod.status(self.root, ["site-dns.service", "sing-box.service"])

        self.run.side_effect = run
        ipv6_mod.policy_state.save(self.root / "intent.json", {"connected": False})
        self.assertEqual(ipv6_mod.mode(self.root), "off")
        (self.root / "ipv6-state.json").unlink()
        self.assertEqual(ipv6_mod.mode(self.root), "on")
        config.return_value = {"mode": "underlay", "enable": False, "dnsIngress": "fd53:53:53::53",
                               "tailscaleInterface": "tailscale0", "tailscalePorts": [41641, 41642]}
        ipv6_mod.initialize(self.root)
        self.assertEqual(ipv6_mod.guard_status(), "underlay")
        self.assertTrue(ipv6_mod.ipv4_only(self.root))
        link("wlan0", "1", physical=True)
        link("veth0", "0")
        connected.extend(["wlan0", "veth0"])
        reapplied.clear()
        ipv6_mod.reconcile(self.root)
        ipv6_mod.reconcile(self.root)
        self.assertEqual(reapplied, ["wlan0"])
        self.assertEqual(ipv6_mod.interface_values(), {"all": "0", "default": "1", "lo": "0", "eth0": "0",
                                                      "wlan0": "0", "tailscale0": "1", "veth0": "1"})

        for target, guard_state in (("on", "inactive"), ("off", "active"), ("underlay", "underlay")):
            with self.subTest(target=target):
                dad.reset_mock()
                ipv6_mod.transition(self.root, target, lambda: None, apply_policy)
                self.assertEqual((ipv6_mod.guard_status(), status()), (guard_state, 0))
                self.assertEqual((ipv6_mod.mode(self.root), ipv6_mod.ipv4_only(self.root),
                                  ipv6_mod.state(self.root)["phase"]), (target, target != "on", "ready"))
                observe.assert_called_with(target != "on")
                self.assertEqual(dad.called, target != "off")
                enabled = {name for name, value in ipv6_mod.interface_values().items() if value == "0"}
                self.assertEqual(enabled, {"on": {"all", "default", "lo", *connected}, "off": set(),
                                           "underlay": {"all", "lo", "eth0", "wlan0"}}[target])
        (sysctl / "veth0/disable_ipv6").write_text("0")
        self.assertEqual(status(), 1)
        ipv6_mod.reconcile(self.root)
        nft("delete", "table", "bridge", ipv6_mod.TABLE)
        self.assertEqual((ipv6_mod.guard_status(), status()), ("partial", 1))
        ipv6_mod.reconcile(self.root)
        self.assertEqual(status(), 0)
        with self.assertRaisesRegex(RuntimeError, "activating DNS and proxy configuration"):
            ipv6_mod.transition(self.root, "on", lambda: None, mock.Mock(side_effect=RuntimeError("DNS failed")))
        ipv6_mod.reconcile(self.root)
        self.assertIn("fd53:53:53::53", nft("list", "table", "inet", ipv6_mod.TABLE).stdout)
        self.assertEqual((ipv6_mod.guard_status(), status()), ("active", 1))
        self.assertEqual((ipv6_mod.mode(self.root), ipv6_mod.state(self.root)["phase"]), ("underlay", "incomplete"))

    def test_ipv6_cli_distinguishes_usage_from_unavailable_underlay(self):
        policy = self.root / "policy.json"
        policy.write_text("{}")
        config = self.root / "runtime.json"
        paths = dict.fromkeys(("base", "fragments", "connections", *runtime.PRIVATE_FILES))
        config.write_text(json.dumps(paths | {"root": str(self.root), "policy": str(policy), "tailscale": False}))
        self.enterContext(mock.patch.object(runtime.os, "geteuid", return_value=0))
        diagnostics = self.enterContext(redirect_stderr(io.StringIO()))
        with mock.patch("sys.argv", ["network-policy-command", "ipv6", "invalid", "--config", str(config)]):
            with self.assertRaises(SystemExit) as usage:
                runtime.main()
            self.assertEqual(usage.exception.code, 2)
        with mock.patch("sys.argv", ["network-policy-command", "ipv6", "underlay", "--config", str(config)]):
            self.assertEqual(runtime.main(), 1)
        checks.expect("underlay mode requires Tailscale" in diagnostics.getvalue(), "diagnostic")
        self.assertEqual(ipv6_mod.mode(self.root), "off")


class ProxyActivation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.previous = self.root / "generation-1"
        self.stage = self.root / "generation-2"
        self.manifest = {runtime.PROXY: {"provider.json": "unchanged"}}
        for generation in (self.previous, self.stage):
            generation.mkdir()
            (generation / "provider.json").write_text("{}")
            runtime.policy_state.save(generation / "activation.json", self.manifest)
            runtime.policy_state.save(generation / "listeners.json", {runtime.PROXY: []})
        runtime.publish(self.root, self.previous)
        observed = self.root / "underlay.json"
        binding = {"interface": "eth0", "ipv4": "192.0.2.2"}
        for path in (observed, self.root / "active-underlay.json"):
            runtime.policy_state.save(path, binding)

        self.main_pid, self.n_restarts = 123, 1
        self.operations = []
        self.enterContext(mock.patch.object(runtime.underlay, "STATE", observed))
        self.enterContext(mock.patch.object(runtime.ipv6, "tunnel_state", return_value="connected"))
        self.enterContext(mock.patch.object(runtime, "command", side_effect=self.systemctl))
        self.clock = self.enterContext(mock.patch.object(runtime, "time"))
        self.clock.monotonic.side_effect = count().__next__

    def systemctl(self, program, action, *args, **kwargs):
        self.assertEqual((program, args[-1]), ("systemctl", runtime.PROXY))
        output = ""
        if action == "show":
            state = {"ActiveState": "active", "MainPID": str(self.main_pid), "NRestarts": str(self.n_restarts),
                     "Result": "success", "ExecMainStatus": "0"}
            keys = args[0].removeprefix("--property=").split(",")
            output = "\n".join(state[k] if "--value" in args else f"{k}={state[k]}" for k in keys)
        else:
            self.operations.append(action)
            if action == "reset-failed":
                self.n_restarts = 0
            elif action == "start":
                self.main_pid = 124
        return subprocess.CompletedProcess((program, action, *args), 0, output.encode())

    def apply(self):
        return runtime.activate(SimpleNamespace(root=self.root, action="apply"), self.stage, self.manifest)

    def test_apply_keeps_proxy_with_historical_restart(self):
        self.assertEqual(self.apply(), self.previous)
        self.assertEqual((self.root / "current").resolve(), self.stage)
        self.assertIn(self.operations, ([], ["stop", "reset-failed", "start"]))
        checks.expect(not self.operations, "restart", self.operations)

    def assert_restart_rejected(self):
        def auto_restart(_delay):
            self.main_pid += 1
            self.n_restarts += 1
            self.clock.sleep.side_effect = None

        self.clock.sleep.side_effect = auto_restart
        with self.assertRaisesRegex(ValueError, r"sing-box\.service failed during policy activation") as failure:
            self.apply()
        self.assertEqual((self.root / "current").resolve(), self.previous)
        self.assertFalse(getattr(failure.exception, "__notes__", []))

    def test_apply_rejects_new_restart_of_kept_proxy(self):
        self.assert_restart_rejected()
        self.assertEqual(self.n_restarts, 2)
        self.assertEqual(self.operations, [])

    def test_apply_rejects_first_restart_of_replaced_proxy(self):
        self.main_pid = 0
        self.assert_restart_rejected()
        self.assertEqual(self.n_restarts, 1)
        self.assertEqual(self.operations, ["stop", "reset-failed", "start"])

    def test_apply_starts_inactive_enabled_dns_unit_and_restores_prior_state_on_rollback(self):
        dns_unit = "site-dns.service"
        manifest = {
            runtime.PROXY: {"provider.json": "unchanged"},
            dns_unit: {"dnsdist.conf": "unchanged"},
        }
        for generation in (self.previous, self.stage):
            runtime.policy_state.save(generation / "activation.json", manifest)
            runtime.policy_state.save(generation / "listeners.json", {runtime.PROXY: [], dns_unit: []})

        unit_states = {
            runtime.PROXY: {"ActiveState": "active", "MainPID": "123", "NRestarts": "0"},
            dns_unit: {"ActiveState": "inactive", "MainPID": "0", "NRestarts": "0"},
        }
        actions = []
        fail_proxy_ready = False

        def run_units(program, action, *args, **kwargs):
            self.assertEqual(program, "systemctl")
            if action == "show":
                unit = args[-1]
                if "ExecMainStatus" in args[0]:
                    actions.append(("probe", unit))
                info = unit_states[unit] | {"Result": "success", "ExecMainStatus": "0"}
                keys = args[0].removeprefix("--property=").split(",")
                output = "\n".join(info[k] if "--value" in args else f"{k}={info[k]}" for k in keys)
                return subprocess.CompletedProcess((program, action, *args), 0, output.encode())
            actions.append((action, *args))
            for unit in args:
                if unit not in unit_states:
                    continue
                if action == "stop":
                    unit_states[unit].update(ActiveState="inactive", MainPID="0")
                elif action == "reset-failed":
                    unit_states[unit]["NRestarts"] = "0"
                elif action == "start":
                    unit_states[unit].update(ActiveState="active", MainPID="321")
            return subprocess.CompletedProcess((program, action, *args), 0, b"")

        def crash_proxy_during_readiness(_delay):
            nonlocal fail_proxy_ready
            if fail_proxy_ready and actions[-1] == ("probe", runtime.PROXY):
                fail_proxy_ready = False
                unit_states[runtime.PROXY]["ActiveState"] = "failed"

        self.clock.sleep.side_effect = crash_proxy_during_readiness
        with mock.patch.object(runtime, "command", side_effect=run_units):
            fail_proxy_ready = True
            with self.assertRaisesRegex(ValueError, r"sing-box\.service failed during policy activation") as failure:
                runtime.activate(SimpleNamespace(root=self.root, action="apply"), self.stage, manifest)
            self.assertFalse(getattr(failure.exception, "__notes__", []))
            self.assertEqual((self.root / "current").resolve(), self.previous)
            self.assertEqual(unit_states[dns_unit]["ActiveState"], "inactive")
            self.assertEqual(actions.count(("start", dns_unit)), 1)

            actions.clear()
            unit_states[runtime.PROXY]["ActiveState"] = "active"
            self.assertEqual(
                runtime.activate(SimpleNamespace(root=self.root, action="apply"), self.stage, manifest),
                self.previous,
            )
            self.assertEqual((self.root / "current").resolve(), self.stage)
            self.assertEqual(unit_states[dns_unit]["ActiveState"], "active")
            self.assertIn(("start", dns_unit), actions)
            self.assertLess(actions.index(("probe", dns_unit)), actions.index(("probe", runtime.PROXY)))


class NetOperator(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.current = self.root / "generation-test"
        self.current.mkdir()
        runtime.publish(self.root, self.current)
        self.pins = self.root / "selections.json"
        self.config = self.root / "net-config.json"
        self.runtime_config = self.root / "runtime.json"
        self.snapshot = self.root / "public-status.json"
        self.enterContext(mock.patch.object(net, "PUBLIC_STATUS", self.snapshot))
        self.enterContext(mock.patch.object(os, "geteuid", return_value=0))
        self.save("net-config.json", {"runtimeConfig": str(self.runtime_config), "runtimeCommand": "/store/command",
                                     "excludeScript": "/store/exclude.py",
                                     "excludePolicy": str(self.root / "exclude.json"), "dnsClient": "/store/client.conf",
                                     "systemctl": "systemctl", "resolvectl": "resolvectl", "journalctl": "journalctl",
                                     "tail": "tail", "regexTool": "route-regex"})
        self.save("exclude.json", {"state": str(self.root), "upstreams": ["tls://default.test"]})
        self.runtime = {"root": str(self.root), "selections": str(self.pins), "dnsdist": "dnsdist",
                        "sing_box": "sing-box", "clash_port": None}
        self.save("runtime.json", self.runtime)
        self.save("intent.json", {"connected": True})
        self.save("veto-state.json", {"mode": "protect"})
        self.save("ipv6-state.json", {"mode": "underlay", "phase": "ready"})
        self.save("underlay.json", {"interface": "eth1", "gateway": "192.168.1.1", "ipv4": "192.168.1.10",
                                    "ignored": "private-link-data"})
        self.enterContext(mock.patch.object(public.underlay, "STATE", self.root / "underlay.json"))
        self.enterContext(mock.patch.object(public.ipv6, "guard_status", return_value="underlay"))
        self.services = {"site_dns": "active", "sing_box": "active", "mullvad": "connected", "tailscale": "active"}
        self.enterContext(mock.patch.object(public, "service_states", side_effect=lambda _ts: self.services.copy()))
        self.groups = {"proxy": {"exits": ["edge", "west"]}, "ai": "proxy",
                       "video": {"exits": ["west"]}}
        self.save("current/summary.json", {"generation": "7f3a9c12e4b08d11"})
        self.save("current/provider.json", {"groups": {"proxy": {"exits": ["edge"]}},
                                            "outbounds": [{"server": "private.test", "password": "not-public"}]})
        self.save("current/purposes-meta.json", public.purpose_metadata(self.groups, ["extra"], {"ai": "edge"}))
        self.assertTrue(public.refresh(self.root))

    def save(self, name, value):
        runtime.policy_state.save(self.root / name, value)

    def cli(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            try:
                result = net.main(list(args), self.config, "/store/net")
            except SystemExit as exit_:
                result = exit_.code
        self.assertEqual(result, code, (args, out.getvalue(), err.getvalue()))
        if code == 0:
            self.assertEqual(err.getvalue(), "")
        return out.getvalue(), err.getvalue()

    def clash_server(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                calls.append((self.path, self.headers["Authorization"]))
                proxies = {"proxy": {"now": "自动 · edge"}, "自动 · edge": {"now": "node"},
                           "node": {"history": [{"delay": 99}, {"delay": 18}]},
                           "video": {"now": "private.test"}, "private.test": {"history": [{"delay": 0}]}}
                connections = [{"id": "1", "metadata": {"host": "Search.test", "destinationIP": "192.0.2.1",
                                                        "destinationPort": "443"},
                                "rule": "Domain", "rulePayload": "example", "chains": ["east", "auto"],
                                "upload": 30, "download": 100}]
                data = {"proxies": proxies} if self.path == "/proxies" else {"connections": connections}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

        server = self.enterContext(serve(ThreadingHTTPServer(("127.0.0.1", 0), Handler)))
        port = server.server_address[1]
        self.save("runtime.json", self.runtime | {"clash_port": port})
        (self.root / "clash-secret").write_text("synthetic-bearer-token\n")
        return port, calls

    def test_atomic_public_snapshot_uses_only_public_labels_and_leaf_latency(self):
        port, calls = self.clash_server()
        self.save("last-error.json", {"phase": "candidate validation", "summary": "private-log-body"})
        old = self.snapshot.open()
        with old:
            self.assertTrue(public.refresh(self.root, clash_port=port))
            self.assertNotEqual(os.fstat(old.fileno()).st_ino, self.snapshot.stat().st_ino)
            self.assertIsNone(json.load(old)["issue"])
        self.assertEqual(calls, [("/proxies", "Bearer synthetic-bearer-token")])
        self.assertEqual(self.snapshot.stat().st_mode & 0o777, 0o644)
        for name in ("intent.json", "veto-state.json", "ipv6-state.json", "last-error.json"):
            self.assertEqual((self.root / name).stat().st_mode & 0o777, 0o600)
        raw = self.snapshot.read_text()
        for sensitive in ("private.test", "not-public", "private-link-data", "synthetic-bearer-token", "private-log-body"):
            self.assertNotIn(sensitive, raw)
        data = json.loads(raw)
        self.assertRegex(data["updated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(data["suggested_action"], "net check")
        expected = {"active": "自动 · edge", "latency_ms": 18, "pinned": "edge",
                    "target": "proxy", "exits": ["edge", "west"]}
        for alias in ("ai", "proxy", "extra"):
            self.assertEqual(data["purposes"][alias], expected)
        self.assertIsNone(data["purposes"]["video"]["latency_ms"])
        self.assertEqual(public.selection({"a": {"now": "b"}, "b": {"now": "a"}}, "a"), ("b", None))
        self.assertTrue(boot_veto.downgrade_from_protect(self.root, runner=mock.Mock()))
        self.assertEqual(json.loads(self.snapshot.read_text())["gate"], "lock")
        boot_veto.apply(self.root, "closed", runner=mock.Mock())
        self.assertEqual(json.loads(self.snapshot.read_text())["gate"], "closed")

    def test_fast_unprivileged_status_json_waybar_and_color(self):
        with (mock.patch.object(os, "geteuid", return_value=1000),
              mock.patch.object(subprocess, "Popen", side_effect=AssertionError("status spawned a child")),
              mock.patch.object(os, "execv", side_effect=AssertionError("status tried sudo"))):
            for command in ((), ("status",), ("status", "--json")):
                start = time.perf_counter()
                text, _ = self.cli(*command)
                self.assertLess(time.perf_counter() - start, 0.030)
                if "--json" in command:
                    self.assertEqual(text, self.snapshot.read_text())
                else:
                    self.assertNotIn("\033", text)
                    for marker in ("Gate", "Underlay", "Services", "Purposes", "Issue", "Action", "eth1", "IPv6"):
                        self.assertIn(marker, text)
            data = json.loads(self.snapshot.read_text())
            data["purposes"]["proxy"]["latency_ms"] = 18
            for gate, intent, issue, text, style in (
                ("protect", "protect", None, " Protect · 18ms", "protected"),
                ("lock", "lock", None, " Lock", "locked"),
                ("closed", "protect", None, " Closed", "critical"),
                ("lock", "protect", None, " Lock !", "degraded"),
                ("protect", "protect", "<test & value>", " Protect !", "degraded"),
            ):
                data.update(gate=gate, intent=intent, issue=issue)
                self.save("public-status.json", data)
                output, _ = self.cli("status", "--waybar")
                self.assertEqual(len(output.splitlines()), 1)
                result = json.loads(output)
                self.assertEqual((result["class"], result["text"]), (style, text))
                if issue:
                    self.assertIn("&lt;test &amp; value&gt;", result["tooltip"])
            with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()) as stream:
                stream.isatty = lambda: True
                self.assertEqual(net.status([]), 0)
                self.assertEqual(stream.getvalue().count("\033["), 2)
                os.environ["NO_COLOR"] = ""
                stream.seek(0)
                stream.truncate()
                net.status([])
                self.assertNotIn("\033", stream.getvalue())
        self.snapshot.unlink()
        self.assertIn("net status", self.cli("status", code=1)[1])

    def test_usage_and_privilege_paths(self):
        for argv in (["unknown"], ["status", "--json", "--waybar"], ["watch", "--interval", "nan"],
                     ["watch", "--interval", "0"], ["trace", "a:70000"], ["trace", "bad host"],
                     ["ipv6", "maybe"], ["logs", "-n", "-1"], ["exit", "set", "ai"], ["lock", "now"]):
            self.assertIn("usage:", self.cli(*argv, code=2)[1])
        with (mock.patch.object(os, "geteuid", return_value=1000), mock.patch("sys.stdin.isatty", return_value=False) as tty,
              mock.patch.object(subprocess, "run") as probe, mock.patch.object(os, "execv", side_effect=SystemExit(0)) as run):
            probe.return_value.returncode = 1
            self.assertEqual(self.cli("lock", code=1), ("", "net lock: root privileges required "
                                                          "(run in an interactive terminal or via sudo)\n"))
            run.assert_not_called()
            probe.return_value.returncode = 0
            self.cli("check")
            run.assert_called_once_with(net.SUDO, ["sudo", "-n", "--", "/store/net", "check"])
            tty.return_value = True
            self.cli("ipv6", "off")
            run.assert_called_with(net.SUDO, ["sudo", "--", "/store/net", "ipv6", "off"])
            self.cli("direct", "--dns", "tls://1.1.1.1", "--", "echo", "ok")
            self.assertEqual(run.call_args.args[1][-5:], ["--dns", "tls://1.1.1.1", "--", "echo", "ok"])
            self.assertTrue(run.call_args.args[1][2].endswith("/exclude.py"))

    def test_lock_protect_and_runtime_return_codes(self):
        with mock.patch.object(subprocess, "run") as command:
            self.assertIn("Protect", self.cli("protect")[0])
            command.assert_called_with(["/store/command", "lockdown", "connect"], check=True)
            self.assertIn("expected lock", self.cli("lock", code=1)[1])
            self.save("veto-state.json", {"mode": "lock"})
            self.save("intent.json", {"connected": False})
            self.services.update(sing_box="inactive", mullvad="disconnected")
            public.refresh(self.root)
            self.assertIn("Lock", self.cli("lock")[0])
            command.assert_called_with(["/store/command", "lockdown", "disconnect"], check=True)
            self.assertIn("expected inactive", self.cli("status")[0])
            for args in (["check"], ["apply"], ["ipv6"], ["ipv6", "on"], ["ipv6", "off"], ["ipv6", "underlay"]):
                for code in (0, 1):
                    command.return_value.returncode = code
                    self.cli(*args, code=code)
                    expected = ["ipv6", "status"] if args == ["ipv6"] else args
                    command.assert_called_with(["/store/command", *expected])

    def test_watch_bearer_filter_and_rates(self):
        _, calls = self.clash_server()
        with mock.patch.object(os, "geteuid", return_value=1000), mock.patch.object(subprocess, "run") as sudo:
            for term in ("seaRCH", "192.0.2.1:443", "domain", "EAST"):
                table, _ = self.cli("watch", term, "--once")
                for word in ("Search.test", "192.0.2.1:443", "Domain", "east", "↑", "↓"):
                    self.assertIn(word, table)
            self.assertNotIn("Search.test", self.cli("watch", "absent")[0])
            sudo.assert_not_called()
        self.assertEqual(calls, [("/connections", "Bearer synthetic-bearer-token")] * 5)
        connection = {"metadata": {}, "id": "abc", "upload": 250, "download": 350}
        table, _ = net.connection_table([connection], "", {"abc": (50, 100)}, 2)
        self.assertRegex(table, r"100\s+125$")

    def test_exit_authorization_aliases_and_atomic_rollback(self):
        observed = []
        def apply(command, **kwargs):
            if command[-1] == "apply":
                observed.append(json.loads(self.pins.read_bytes()))
                self.assertEqual(self.pins.stat().st_mode & 0o777, 0o600)
        with mock.patch.object(subprocess, "run", side_effect=apply):
            self.cli("exit", "set", "unknown", "edge", code=2)
            self.cli("exit", "set", "video", "edge", code=2)
            self.assertFalse(self.pins.exists())
            self.cli("exit", "set", "proxy", "edge")
            with self.pins.open() as original:
                self.cli("exit", "set", "ai", "west")
                self.assertEqual(json.load(original), {"proxy": "edge"})
            self.assertIn("pinned=west", self.cli("exit")[0])
            self.assertIn("exits=edge, west", self.cli("exit", "status")[0])
            self.cli("exit", "set", "video", "west")
            self.cli("exit", "reset", "ai")
            self.cli("exit", "reset", "all")
        self.assertEqual(observed, [{"proxy": "edge"}, {"proxy": "west"}, {"proxy": "west", "video": "west"},
                                    {"video": "west"}, {}])
        for old in (b'{ "proxy" : "edge" }\n', None):
            if old:
                self.pins.write_bytes(old)
            else:
                self.pins.unlink()
            with mock.patch.object(subprocess, "run", side_effect=[subprocess.CalledProcessError(1, "apply"), None]) as run:
                self.cli("exit", "set", "ai", "west", code=1)
                run.assert_called_with(["/store/command", "refresh-status"], check=False)
            self.assertEqual(self.pins.read_bytes() if self.pins.exists() else None, old)

    def test_trace_matches_active_policy_and_uses_both_dns_views_and_socks5h(self):
        import net_trace
        from tests.fixtures.dns_fixture import Resolver, certificate, encrypted_server
        client, queries = self.enterContext(dns_server("198.18.0.10", "2001:2::10"))
        front, real = self.enterContext(dns_server("192.0.2.11", "2001:db8::11"))
        key, cert = certificate(self.root)
        tls = self.enterContext(encrypted_server(Resolver("cn", 0), "tls", key, cert))
        mixed, calls = self.enterContext(socks_server(tls, 8080))
        policy = {"routeFragments": {
            "00.json": {"final": "proxy"},
            "10.json": {"rules": [{"domain_suffix": "test", "outbound": "direct"},
                                 {"domain": "bad.invalid", "action": "reject"}]}},
            "connectionFragments": {"05.json": {"rules": [
                {"domain": "hello.test", "network": "tcp", "port": 8080, "outbound": "video"},
                {"ip_cidr": ["192.0.2.0/24"], "outbound": "direct"}]}}}
        model = compiler.compile_policy(policy)
        network = {"route": model["connection_route"], "inbounds": [{"tag": "mixed", "listen_port": mixed}],
                   "dns": {"servers": [{"tag": "dns-client", "server_port": client},
                                       {"tag": "dns-policy", "server_port": front}]}}
        self.save("current/summary.json", model["summary"])
        self.save("current/network.json", network)
        self.save("current/dns-groups.json", {"cn": "cn", "global": "global"})
        self.save("current/fakeip-exclude.json", {"domain": ["resolver.test"]})
        self.save("current/ipv6-mode.json", {"ipv4_only": False})
        text, _ = self.cli("trace", "--connect", "http://HELLO.test:8080/path")
        for part in ("10.json/rules/0", "pool=cn", "FakeIP=allocated", "05.json/rules/0 → video",
                     "198.18.0.10 TTL=", "192.0.2.11 TTL=", "2001:2::10", "2001:db8::11", "ms", "SOCKS5h"):
            self.assertIn(part, text)
        self.assertEqual(calls, [("hello.test", 8080)])
        self.assertEqual(queries, [("hello.test", 1), ("hello.test", 28)])
        self.assertEqual(real, queries)
        self.save("current/ipv6-mode.json", {"ipv4_only": True})
        context = net_trace.ssl.create_default_context(cafile=cert)
        with mock.patch.object(net_trace.ssl, "create_default_context", return_value=context):
            text, _ = self.cli("trace", "--connect", f"tls://resolver.test:{tls}")
        self.assertIn("FakeIP=excluded", text)
        self.assertIn("TLSv1.", text)
        self.assertNotIn("AAAA", text)
        self.assertIn("FakeIP=local", self.cli("trace", "bad.invalid")[0])
        self.assertIn("00.json/final → proxy", self.cli("trace", "other.example")[0])
        count = len(queries)
        self.assertIn("05.json/rules/1 → direct", self.cli("trace", "192.0.2.10")[0])
        self.assertEqual(len(queries), count)
        self.assertIn("CONNECT failed", self.cli("trace", "--connect", "192.0.2.10:81", code=1)[1])
        self.assertEqual(net_trace.parse_target("[2001:db8::11]:80"), ("", "2001:db8::11", 80))
        self.assertEqual(net_trace.parse_target("https://example.org"), ("https", "example.org", 443))

    def test_dns_status_and_flush(self):
        self.save("dns.json", ["tls://override.test"])
        result = "SRV|cn|one|1|https|192.0.2.1:443|UP|100|0\nSRV|cn|two|2|tls|192.0.2.2:853|DOWN|7|2\n"
        result += "POOL|cn|4|3|1|2\nPOOL|global|0|0|0|0\n"
        with mock.patch.object(subprocess, "run") as run:
            run.return_value.stdout = result
            text, _ = self.cli("dns")
            self.assertEqual(run.call_args.args[0], ["dnsdist", "-C", "/store/client.conf", "-c", "-e", "dumpDnsStatus()"])
            for part in ("order=1 DoH 192.0.2.1:443", "DOWN", "UP", "order=2 DoT", "queries=7 drops=2",
                         "entries=4", "75.0%", "failovers=2", "tls://override.test"):
                self.assertIn(part, text)
            self.assertNotIn("default.test", text)
            run.return_value.stdout = "4\n"
            run.return_value.returncode = 0
            self.assertIn("expunged 4 entries", self.cli("dns", "flush")[0])
            self.assertEqual(run.call_args_list[-3].args[0][-1], "flushAllCaches()")
            run.assert_called_with(["resolvectl", "flush-caches"], check=True)
            run.return_value.returncode = 3
            self.cli("dns", "flush")
            self.assertEqual(run.call_args.args[0][-1], "systemd-resolved.service")

    def test_log_unit_selection_tail_and_follow(self):
        with (mock.patch.object(net, "DAEMON_LOG", str(self.root / "daemon.log")),
              mock.patch.object(subprocess, "run") as run, mock.patch.object(subprocess, "Popen") as popen):
            (self.root / "daemon.log").touch()
            self.cli("logs", "dns", "-n", "20")
            self.assertEqual(run.call_args.args[0], ["journalctl", "--no-pager", "-n", "20", "-u", "site-dns.service",
                                                      "-u", "site-network-exclude-dns.service"])
            self.cli("logs", "proxy", "--follow")
            self.assertEqual(run.call_args.args[0][-3:], ["-u", "sing-box.service", "-f"])
            self.cli("logs", "tunnel", "-f")
            self.assertIn("site-network-routing.service", run.call_args.args[0])
            self.assertIn("site-network-underlay.service", run.call_args.args[0])
            self.assertIn("site-container-network.service", run.call_args.args[0])
            self.assertIn(net.DAEMON_LOG, popen.call_args.args[0])
            popen.return_value.terminate.assert_called_once()
            self.cli("logs", "--lines", "5")
            units = run.call_args_list[-2].args[0]
            for unit in ("site-dns", "sing-box", "mullvad-daemon", "site-network-policy", "site-network-connect",
                         "site-network-veto-reconcile", "site-network-exclude-dns"):
                self.assertIn(unit + ".service", units)
            run.assert_called_with(["tail", "-n", "5", net.DAEMON_LOG], check=True)

    def test_check_and_apply_print_rule_and_final_changes(self):
        previous, candidate = self.current, self.root / "generation-next"
        candidate.mkdir()
        for path, name in ((previous, "direct"), (candidate, "proxy")):
            model = compiler.compile_policy({"routeFragments": {"10.json": {
                "final": name, "rules": [{"domain": "one.test", "outbound": name}]}}})
            runtime.policy_state.save(path / "summary.json", model["summary"])
        for action, label in (("check", "Validated"), ("apply", "Applied")):
            args = SimpleNamespace(root=self.root, action=action, sing_box=True)
            if action == "apply":
                runtime.publish(self.root, candidate)
            with redirect_stdout(io.StringIO()) as output:
                runtime.show_policy(args, candidate, previous if action == "apply" else None)
            text = output.getvalue()
            for marker in (label, "10.json (declarative)", "- 10.json/rules/0 -> direct", "+ 10.json/rules/0 -> proxy",
                           "- 10.json/final -> direct", "+ 10.json/final -> proxy"):
                self.assertIn(marker, text)

    def test_failed_prepare_keeps_private_log_and_reports_sanitized_location(self):
        args = SimpleNamespace(root=self.root, group="network", ipv4_only=False,
                               config=self.config, prepare_command="prepare", action="check")
        message = b"ValueError: 05-bad.json/rules/2: unknown rule_set tag password=private-fixture\n"
        failure = subprocess.CalledProcessError(1, "prepare", b"private stdout\n", message)
        with (mock.patch.object(runtime.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=42)),
              mock.patch.object(runtime.os, "chown"), mock.patch.object(runtime, "stage_inputs"),
              mock.patch.object(runtime, "command", side_effect=failure), redirect_stderr(io.StringIO()) as diagnostics):
            with self.assertRaisesRegex(ValueError, "Candidate validation failed"):
                runtime.validate_candidate(args, self.root / "candidate")
        log = self.root / "last-prepare.log"
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(log.read_bytes(), failure.stdout + message)
        self.assertIn("05-bad.json/rules/2: unknown rule_set tag", diagnostics.getvalue())
        self.assertNotIn("private", diagnostics.getvalue())

    def test_bash_completion_uses_public_exits_and_delegates_command(self):
        script = (ROOT / "scripts/network/net-completion.bash").read_text()
        script = script.replace("/run/site-network-policy/public-status.json", str(self.snapshot))
        script += """
_command_offset() { COMPREPLY=("delegated-$1"); }
COMP_WORDS=(net "$@")
COMP_CWORD=$#
_net_complete
printf '%s\\n' "${COMPREPLY[@]}"
"""
        def complete(*words):
            return subprocess.check_output(["bash", "-c", script, "bash", *words], text=True).splitlines()
        self.assertEqual(complete("tra"), ["trace"])
        self.assertEqual(complete("status", "--w"), ["--waybar"])
        self.assertEqual(complete("exit", "set", "v"), ["video"])
        self.assertEqual(complete("exit", "set", "ai", ""), ["edge", "west"])
        self.assertIn("all", complete("exit", "reset", ""))
        self.assertEqual(complete("direct", "--dns", "tls://1.1.1.1", "--", "ec"), ["delegated-5"])
        self.assertEqual(complete("logs", "--l"), ["--lines"])
        self.assertEqual(complete("ipv6", "und"), ["underlay"])


if __name__ == "__main__":
    checks.run_tests("policy")
