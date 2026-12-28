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
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.fixtures import vm_network_fixture as fixture
from tests.fixtures.dns_fixture import Resolver, plain_server
from tests.fixtures.network_fixture import dns_server, serve, socks_server
from tests.support import ROOT, load_script
from tests.upgrade import checks
from tests.vm.network_common import audit_observations, continuous_records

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

    def test_prune_across_ipv4_ipv6_and_gateway_restore(self):
        self.assert_surviving_bridges()
        self.assertEqual(self.writes[0][6:9], ("172.19.0.0/16", "dev", "br-pruned"))

        self.links.add("br-pruned")
        self.table["-6"].clear()
        self.writes.clear()
        self.main["-4"].remove(self.pruned)
        self.main["-6"].insert(0, dict(dst="fd12:3456:789b::/64", dev="br-pruned"))
        self.assert_surviving_bridges()
        self.assertEqual(self.writes[0][1:4], ("-6", "route", "replace"))

        self.links.add("br-pruned")
        self.table["-6"].clear()
        self.writes.clear()
        (self.sysctl / "br-pruned").mkdir()
        (self.sysctl / "br-pruned/disable_ipv6").write_text("0")
        self.assert_surviving_bridges()
        self.assertEqual(self.writes[0][1:4], ("-6", "address", "replace"))

    def test_netlink_errors_require_matching_operation_and_changed_target(self):
        down4, down6 = "Error: Device for nexthop is not up.", "Error: Nexthop device is not up."
        source4, source6 = "Error: Invalid prefsrc address.", "Error: Invalid source address."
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

    def test_failed_delete_unrelated_change_and_exhaustion(self):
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

        self.links.update(("br-pruned", "br-compose"))
        self.writes.clear()
        addresses = iter((2, 3, 4))
        self.before_write = lambda: self.pruned.update(prefsrc=f"172.19.0.{next(addresses)}")
        self.failure = subprocess.CalledProcessError(2, "ip", stderr="Error: Invalid prefsrc address.")
        with self.assertRaises(subprocess.CalledProcessError):
            docker_network.reconcile(None)
        self.assertEqual([cmd[-1] for cmd in self.writes], ["172.19.0.1", "172.19.0.2", "172.19.0.3"])

        self.writes.clear()
        self.main["-4"].remove(self.pruned)
        self.table["-4"].append(self.pruned)
        self.table["-6"] = [self.compose]
        self.failure = subprocess.CalledProcessError(2, "ip", stderr="RTNETLINK answers: No such process")
        self.before_write = lambda: None
        with self.assertRaises(subprocess.CalledProcessError):
            docker_network.reconcile(None)
        self.before_write = lambda: (self.links.remove("br-pruned"), self.table["-4"].remove(self.pruned))
        self.assert_surviving_bridges()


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

        window.write_text("closed")
        with log.open() as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            snapshot = [json.loads(line) for line in handle]
        release.set()
        self.assertEqual(client.recv(512), packets[0])
        reopened = json.dumps(dict(window="recovery", ipv4_only=True, ipv6_grant=None))
        for packet, marker in zip(packets[1:], ("closed", "{", None, reopened), strict=True):
            window.unlink() if marker is None else window.write_text(marker)
            client.send(packet)
            self.assertEqual(client.recv(512), packet)

        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(snapshot, rows[:1])
        self.assertEqual([row["window"] for row in rows], ["online", "closed", None, None, "recovery"])
        for row in rows[1:-1]:
            with self.subTest(row=row), self.assertRaises(AssertionError):
                list(continuous_records([row]))

    def test_link_recovery_manual_disconnect_and_reboot(self):
        checkpoints, phase_ids = [], count()
        local, peer = "local-first", "exit-peer"
        sources = {"4": "192.168.1.10", "6": "2001:db8:10::10"}
        expected = {(origin, "direct", family, kind): sources[family]
                    for origin in ("local", "exit") for family in sources for kind in ("tcp", "udp")}
        expected["local", "proxy", "4", "udp"] = "192.168.1.20"
        expected["local", "proxy", "6", "udp"] = "2001:db8:10::20"

        def checkpoint(mode, *, instance=local, ipv4_only=False, **details):
            phase = f"{next(phase_ids)}-{mode}"
            senders = {
                origin: [{"instance": sender, "flow": f"{policy}/{family}/{kind}", "phase": phase}
                         for owner, policy, family, kind in expected if owner == origin]
                for origin, sender in (("local", instance), ("exit", peer))
            }
            checkpoints.append({"phase": phase, "mode": mode, "senders": senders, "ipv4_only": ipv4_only, **details})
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
        checkpoint("blocked", outage=dict(before=first_loss, offline=first_loss, resume=first_loss,
                                          resumable=(online, stopping)))
        first_recovery = checkpoint("recovery")
        rows.append(received(online, first_recovery, 2383, family="6"))
        for family, seq in (("4", 4375), ("6", 4397)):
            rows.extend(received(first_recovery, first_recovery, i, "udp", family=family, policy="proxy")
                        for i in range(seq - 11, seq))
        rows.append(received(first_recovery, first_recovery, 2384, sender=peer, connection=2))
        eth1 = dict(ifindex=3, carrier=0, carrier_changes=7, tx_packets=12000, tx_bytes=5000000)
        next_online = checkpoint("before-link-loss", eth1=eth1)
        unplug = len(rows)
        next_stopping = checkpoint("carrier-loss")
        rows.append(received(next_online, first_recovery, 4375, "udp", policy="proxy"))
        rows.append(received(next_online, first_recovery, 4397, "udp", family="6", policy="proxy"))
        loss = len(rows)
        cable_blocked = checkpoint("blocked", outage=dict(before=unplug, offline=unplug, resume=loss,
                                                          resumable=(next_online, next_stopping), eth1=eth1.copy()))
        cable_idx = len(checkpoints) - 1
        recovery = checkpoint("recovery")
        pending = received(online, recovery, 2383)
        rows += [pending, received(recovery, recovery, 2384, connection=2),
                 received(next_online, recovery, 2385, sender=peer, connection=2)]
        restricted = len(rows)
        checkpoint("ipv6-off", ipv4_only=True)
        rows.append(received(recovery, recovery, 2385, connection=2, ipv4_only=True))
        dual = checkpoint("ipv6-on")
        rows.append(received(dual, recovery, 2385, family="6", connection=2, grant=dual))
        checkpoint("ipv6-underlay", ipv4_only=True)
        manual = len(rows)
        checkpoint("blocked", ipv4_only=True, outage=dict(before=0, offline=manual, resume=manual, resumable=()))
        connect = checkpoint("recovery", ipv4_only=True)
        rows.append(received(connect, connect, 2387, connection=4, ipv4_only=True))
        checkpoint("ipv6-on")
        checkpoint("power-transition")
        checkpoint("blocked", instance="local-next", ipv4_only=True)
        restart = checkpoint("activate", instance="local-next", ipv4_only=True)
        rows.append(received(restart, restart, 1, sender="local-next", ipv4_only=True))
        audit_observations(rows, checkpoints, expected)

        altered = copy.deepcopy(checkpoints)
        altered[cable_idx]["outage"]["eth1"]["tx_packets"] += 1
        with self.assertRaisesRegex(AssertionError, "eth1 changed"):
            audit_observations(rows, altered, expected)

        for position, replacement in (
            (unplug, received(cable_blocked, first_recovery, 4375, "udp", policy="proxy")),
            (loss + 1, rows[loss + 1] | {"peer": "192.168.1.20"}),
            (loss, pending | {"window": "closed"}),
            (restricted, received(recovery, recovery, 2384, family="6", ipv4_only=True)),
            (-1, received(restart, restart, 2390, ipv4_only=True)),
        ):
            bad = rows.copy()
            bad[position] = replacement
            with self.assertRaises(AssertionError):
                audit_observations(bad, checkpoints, expected)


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
            addresses[0]["addr_info"] = info
            selected = underlay.select(routes, links, addresses, physical, family=4)
            self.assertEqual((selected["interface"], selected["ipv4"]), ("eth1", "192.0.2.20"))
        self.assertEqual(underlay.select(routes, links, addresses, physical, family=6)["interface"], "eth0")
        addresses[0]["addr_info"] = [stable | {"local": "192.0.2.10"}]
        self.assertEqual(underlay.select(routes, links, addresses, physical, family=4)["interface"], "eth0")
        links[0]["operstate"] = "DOWN"
        self.assertEqual(underlay.select(routes, links, addresses, physical, family=4)["interface"], "eth1")

    def test_underlay_watch_probe_retry_reconcile_retry_and_locking(self):
        observed = {"interface": "eth1", "ipv4": "192.0.2.2"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path, lock_path = root / "underlay.json", root / ".lock"
            runtime.policy_state.save(path, observed)
            ino = path.stat().st_ino
            reconciled, monitor, selector = [], mock.Mock(), mock.MagicMock()
            monitor.poll.return_value = None
            selector.select.side_effect = lambda timeout: (
                [] if not reconciled and path.stat().st_ino == ino and abs(timeout - 1.0) < 1e-6 else (_ for _ in ()).throw(StopIteration)
            )
            with (mock.patch.object(underlay, "observe", side_effect=[subprocess.CalledProcessError(1, "ip"), ValueError("bad"), None]),
                  mock.patch.object(underlay.selectors, "DefaultSelector") as sel_cls,
                  mock.patch.object(underlay.signal, "signal"), mock.patch.object(underlay, "notify_ready") as notify,
                  mock.patch.object(underlay.time, "monotonic", return_value=0),
                  mock.patch.object(underlay.subprocess, "run", side_effect=lambda cmd, **_: reconciled.append((cmd, json.loads(path.read_text()))))):
                sel_cls.return_value.__enter__.return_value = selector
                with self.assertRaises(StopIteration):
                    underlay.watch(path, "policy-command", lambda: monitor, lock_path=lock_path)
                notify.assert_called_once()
            self.assertEqual(reconciled, [(["policy-command", "reconcile-runtime"], None)])

            attempts = 0
            def flaky_reconcile(cmd, **kwargs):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise subprocess.CalledProcessError(1, cmd)
                if attempts == 2:
                    raise OSError("temporarily unavailable")

            selector.select.side_effect = [[], [], StopIteration]
            with (mock.patch.object(underlay, "observe", return_value=observed),
                  mock.patch.object(underlay.selectors, "DefaultSelector") as sel_cls,
                  mock.patch.object(underlay.signal, "signal"), mock.patch.object(underlay, "notify_ready"),
                  mock.patch.object(underlay.time, "monotonic", return_value=0),
                  mock.patch.object(underlay.subprocess, "run", side_effect=flaky_reconcile),
                  redirect_stderr(io.StringIO()) as err):
                sel_cls.return_value.__enter__.return_value = selector
                with self.assertRaises(StopIteration):
                    underlay.watch(path, "policy-command", lambda: monitor, lock_path=lock_path)
            self.assertEqual(attempts, 3)
            self.assertIn("Underlay runtime reconciliation failed", err.getvalue())

            events, obs_iter = [], iter([None, observed])
            def while_locked(fn):
                def wrapped(*args):
                    with lock_path.open("a") as lk, self.assertRaises(BlockingIOError):
                        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fn(*args)
                return wrapped

            def after_publish(ev):
                with lock_path.open("a") as lk:
                    fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    events.append((ev, json.loads(path.read_text())))

            path.unlink()
            selector.select.side_effect = [[True], [], StopIteration]
            with (mock.patch.object(underlay, "observe", side_effect=while_locked(lambda: next(obs_iter))),
                  mock.patch.object(underlay.policy_state, "save", side_effect=while_locked(underlay.policy_state.save)),
                  mock.patch.object(underlay.selectors, "DefaultSelector") as sel_cls,
                  mock.patch.object(underlay.signal, "signal"), mock.patch.object(underlay.os, "read", return_value=b"route"),
                  mock.patch.object(underlay, "notify_ready", side_effect=lambda: after_publish("ready")),
                  mock.patch.object(underlay.subprocess, "run", side_effect=lambda cmd, check: after_publish(cmd))):
                sel_cls.return_value.__enter__.return_value = selector
                with self.assertRaises(StopIteration):
                    underlay.watch(path, "policy-command", lambda: monitor, lock_path=lock_path)
            self.assertEqual(events, [("ready", None), (["policy-command", "reconcile-runtime"], None),
                                      (["policy-command", "reconcile-runtime"], observed)])

    def test_policy_state_permissions_symlinks_and_fifos(self):
        with tempfile.TemporaryDirectory() as directory, fifo_timeout():
            root = Path(directory)
            lock_path = root / "policy" / ".lock"
            prev_umask = os.umask(0o022)
            try:
                with runtime.policy_state.locked(lock_path):
                    self.assertEqual(lock_path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(lock_path.parent.stat().st_mode & 0o777, 0o700)
                os.umask(0o000)
                intent = root / "saved" / "intent.json"
                runtime.policy_state.save(intent, {"connected": True})
                self.assertEqual((intent.stat().st_mode & 0o777, intent.parent.stat().st_mode & 0o777), (0o600, 0o700))
                os.umask(0o777)
                runtime.policy_state.save(intent, {"connected": False})
                self.assertEqual(intent.stat().st_mode & 0o777, 0o600)
            finally:
                os.umask(prev_umask)

            sentinel = object()
            self.assertIs(runtime.policy_state.read(root / "missing.json", sentinel), sentinel)
            with self.assertRaises(ValueError):
                runtime.policy_state.read(root)

            gen = root / "generation-1"
            gen.mkdir()
            (gen / "activation.json").write_text('{"ok": true}')
            (root / "current").symlink_to(gen, target_is_directory=True)
            self.assertEqual(runtime.policy_state.read(root / "current/activation.json"), {"ok": True})

            sym = root / "sym.json"
            sym.symlink_to(gen / "activation.json")
            with self.assertRaises(OSError) as err:
                runtime.policy_state.read(sym)
            self.assertEqual(err.exception.errno, errno.ELOOP)
            with self.assertRaises(ValueError):
                runtime.policy_state.save(sym, {"connected": True})
            sym_lock = root / "sym.lock"
            sym_lock.symlink_to(root / "target")
            with self.assertRaises(OSError), runtime.policy_state.locked(sym_lock):
                pass

            fifo = root / "fifo"
            os.mkfifo(fifo)
            with self.assertRaises(ValueError), runtime.policy_state.locked(fifo):
                pass
            with self.assertRaisesRegex(ValueError, "regular file"):
                runtime.policy_state.read(fifo)

    def test_stage_inputs_filters_fragment_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            provider = root / "provider.json"
            provider.write_text("{}")
            fragments, connections = root / "route.d", root / "connection.d"
            for source in (fragments, connections):
                source.mkdir()
                (source / "10-valid.json").write_text("{}")
                (source / "20-valid.jsonc").write_text("// overrides\n{}")
                (source / "ignored.srs").write_bytes(b"binary")
                (source / "nested.json").mkdir()
                (source / "30-link.json").symlink_to("10-valid.json")
            args = SimpleNamespace(provider=provider, selections=None, fakeip_exclude=None,
                                   wireguard_key=None, wireguard_peer=None, fragments=fragments, connections=connections)
            runtime.stage_inputs(args, root / "inputs")
            for source in (fragments, connections):
                staged = root / "inputs" / source.name
                self.assertEqual({p.name for p in staged.iterdir()}, {"10-valid.json", "20-valid.jsonc", "30-link.json"})
                self.assertEqual((staged / "30-link.json").readlink(), Path("10-valid.json"))

    def test_runtime_reconciles_binding_provider_and_disconnect_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "current").mkdir()
            observed, bound, intent = root / "observed.json", root / "active-underlay.json", root / "intent.json"
            state, tunnel, operations = "failed", "disconnected", []

            def run(*cmd, **_kwargs):
                nonlocal state, tunnel
                operations.append(cmd)
                output = b""
                if cmd[:2] == ("systemctl", "show"):
                    output = f"ActiveState={state}\nMainPID={123 if state == 'active' else 0}\nNRestarts=0\n".encode()
                elif cmd == ("systemctl", "stop", runtime.PROXY):
                    state = "inactive"
                elif cmd == ("systemctl", "start", runtime.PROXY):
                    self.assertEqual(json.loads(bound.read_text()), json.loads(observed.read_text()))
                    state = "active"
                elif cmd == ("mullvad", "disconnect"):
                    tunnel = "disconnected"
                elif cmd in (("systemctl", "start", runtime.CONNECT), ("systemctl", "restart", runtime.CONNECT)):
                    tunnel = "connected"
                return subprocess.CompletedProcess(cmd, 0, output, b"")

            with (mock.patch.object(runtime, "command", side_effect=run),
                  mock.patch.object(runtime.underlay, "STATE", observed),
                  mock.patch.object(runtime, "wait_dns", side_effect=lambda _: operations.append(("ready", runtime.DNS))),
                  mock.patch.object(runtime.ipv6, "tunnel_state", side_effect=lambda: tunnel)):
                runtime.reconcile_runtime(root)
                self.assertEqual((json.loads(intent.read_text()), state), ({"connected": True}, "inactive"))
                first = {"interface": "eth0", "ipv4": "192.0.2.2", "gateway": "192.0.2.1"}
                runtime.policy_state.save(observed, first)
                provider = root / "current/provider.json"
                provider.write_text("{}")
                runtime.reconcile_runtime(root)
                self.assertEqual(state, "active")
                self.assertLess(operations.index(("ready", runtime.DNS)), operations.index(("systemctl", "start", runtime.PROXY)))
                operations.clear()
                runtime.reconcile_runtime(root)
                self.assertNotIn(("systemctl", "start", runtime.PROXY), operations)
                runtime.policy_state.save(observed, first | {"gateway": "192.0.2.3"})
                runtime.reconcile_runtime(root)
                self.assertLess(operations.index(("systemctl", "stop", runtime.PROXY)), operations.index(("systemctl", "start", runtime.PROXY)))
                runtime.reconcile_runtime(root, mode="disconnect")
                operations.clear()
                for link in (first, None, first | {"interface": "wlan0"}):
                    runtime.policy_state.save(observed, link)
                    runtime.reconcile_runtime(root)
                    self.assertEqual((state, tunnel, bound.exists()), ("inactive", "disconnected", False))
                self.assertNotIn(("systemctl", "start", runtime.PROXY), operations)
                runtime.reconcile_runtime(root, mode="connect")
                self.assertEqual((state, tunnel), ("active", "connected"))
                provider.unlink()
                runtime.reconcile_runtime(root)
                self.assertEqual((state, bound.exists()), ("inactive", False))

    def test_unlocked_prepare_and_concurrent_generation_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            policy = root / "policy.json"
            policy.write_text("{}")
            args = SimpleNamespace(root=root, policy=policy, action="check", mode=None)
            modes = []

            def validate(a, _stage):
                modes.append(a.ipv4_only)
                if a.action == "check":
                    self.assertFalse((root / ".lock").exists())
                else:
                    with (root / ".lock").open("a") as lk:
                        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        runtime.policy_state.save(root / "ipv6-state.json", {"ipv4_only": True})

            with (mock.patch.object(runtime, "parse_arguments", return_value=args),
                  mock.patch.object(runtime, "validate_candidate", side_effect=validate),
                  mock.patch.object(runtime, "activate", side_effect=lambda _a, stage, _c: runtime.publish(root, stage)),
                  mock.patch.object(runtime, "show_policy")):
                self.assertEqual(runtime.main(), 0)
                args.action = "apply"
                self.assertEqual(runtime.main(), 0)
            self.assertEqual(modes, [False, False, True])

            validations = []
            def race_once(_a, stage):
                validations.append(stage)
                if len(validations) == 1:
                    with runtime.policy_state.locked(root / ".lock"):
                        prev = (root / "current").resolve(strict=True)
                        conc = root / "generation-concurrent"
                        conc.mkdir()
                        runtime.publish(root, conc)
                        os.rmdir(prev)

            with (mock.patch.object(runtime, "parse_arguments", return_value=args),
                  mock.patch.object(runtime, "validate_candidate", side_effect=race_once),
                  mock.patch.object(runtime, "activate", side_effect=lambda _a, stage, _c: (
                      (root / "current").resolve(strict=True), runtime.publish(root, stage))[0]),
                  mock.patch.object(runtime, "show_policy")):
                self.assertEqual(runtime.main(), 0)
            self.assertEqual(len(validations), 2)

            seq = count(1)
            def race_always(_a, _stage):
                with runtime.policy_state.locked(root / ".lock"):
                    prev = (root / "current").resolve(strict=True)
                    conc = root / f"generation-raced-{next(seq)}"
                    conc.mkdir()
                    runtime.publish(root, conc)
                    os.rmdir(prev)

            with (mock.patch.object(runtime, "parse_arguments", return_value=args),
                  mock.patch.object(runtime, "validate_candidate", side_effect=race_always),
                  mock.patch.object(runtime, "activate") as act_never, redirect_stderr(io.StringIO()) as err):
                self.assertEqual(runtime.main(), 1)
                act_never.assert_not_called()
            self.assertIn("active policy generation changed during validation", err.getvalue())

    def test_native_binary_connection_rules_and_jsonc_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, binary = root / "ips.jsonc", root / "ips.srs"
            rule = {"ip_cidr": ["192.0.2.0/24"]}
            source.write_text(json.dumps({"version": 3, "rules": [rule]}))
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
                compiler.compile_policy({"routeFragments": {"10-domain.json": {"rule_set": [{"type": "remote", "tag": "example"}]}}})

    def test_route_directory_replacement_and_ruleset_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ruleset = root / "domains.json"
            ruleset.write_text(json.dumps({"version": 3, "rules": [{"domain_suffix": "example.com"}]}))
            fragments, connections = root / "route.d", root / "connection.d"
            fragments.mkdir()
            connections.mkdir()
            policy = {"routeFragments": {
                "00-defaults.json": {"final": "proxy"},
                "20-private.json": {"rules": [{"domain_suffix": "home.arpa", "outbound": "private"}]},
                "80-rules.json": {"rule_set": [{"type": "local", "tag": "local", "path": str(ruleset)}],
                                  "rules": [{"rule_set": "local", "outbound": "direct"}]},
            }}
            (fragments / "05-first.json").write_text(json.dumps({"rules": [{"domain": "host.home.arpa", "outbound": "direct"}]}))
            (fragments / "20-private.json").write_text('{"rules": []}')
            (fragments / "99-final.json").write_text('{"final": "direct"}')
            (connections / "03-ip.jsonc").write_text('{ // TCP\n "rules": [{"ip_cidr": "198.18.0.0/15", "port": 443, "outbound": "node-a"},], }')
            (connections / "98-final.jsonc").write_text('{"final": "node-a"}')
            model = compiler.compile_policy(policy, fragments, connections)
            self.assertEqual([r["outbound"] for r in model["connection_route"]["rules"]], ["node-a", "direct", "direct"])
            self.assertEqual(model["connection_route"]["final"], "direct")
            (connections / "98-final.jsonc").rename(connections / "99-z-final.jsonc")
            self.assertEqual(compiler.compile_policy(policy, fragments, connections)["connection_route"]["final"], "node-a")
            ruleset.write_text(json.dumps({"version": 3, "rules": [{"domain": "changed.example"}]}))
            changed = compiler.compile_policy(policy, fragments, connections)
            self.assertNotEqual(model["dns_generation"], changed["dns_generation"])

    def test_lockdown_prepare_and_routing_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "site-network"
            lockdown.prepare(state)
            expected_pub = subprocess.run(["wg", "pubkey"], input=(state / "client.key").read_text(),
                                          text=True, check=True, capture_output=True).stdout
            self.assertEqual((state / "client.pub").read_text(), expected_pub)
            settings_path = state / "mullvad/settings.json"
            self.assertTrue(json.loads(settings_path.read_text())["lockdown_mode"])
            migrated = {"settings_version": 99, "lockdown_mode": True, "allow_lan": False, "extra_field": "kept"}
            settings_path.write_text(json.dumps(migrated))
            lockdown.prepare(state)
            self.assertEqual(json.loads(settings_path.read_text()), migrated)
            settings_path.write_text("{corrupt-json")
            lockdown.prepare(state)
            self.assertTrue(json.loads(settings_path.read_text())["lockdown_mode"])

            root = Path(directory) / "routing"
            root.mkdir()
            rules = {f: {1000: ("lookup", "local")} for f in ("-4", "-6")}

            def ip(command):
                _, fam, *args = command
                if args == ["-j", "rule", "show"]:
                    return SimpleNamespace(stdout=json.dumps([{"priority": p} for p in rules[fam]]))
                _, op, _, prio, *sel = args
                if op == "add":
                    rules[fam][prio] = tuple(sel)
                else:
                    del rules[fam][prio]

            capture = {100: ("fwmark", lockdown.TUNNEL_TABLE, "lookup", "main"), 101: ("lookup", lockdown.TUNNEL_TABLE)}
            underlay6 = {99: ("lookup", "main", "suppress_prefixlength", "0"), 100: capture[100], 101: ("unreachable",)}
            with mock.patch.object(lockdown, "run", side_effect=ip), mock.patch.object(lockdown.ipv6, "mode") as fam_mode:
                for target, exp in (("on", capture), ("underlay", underlay6), ("off", {}), ("on", capture)):
                    fam_mode.return_value = target
                    lockdown.routing(root)
                    self.assertEqual(rules, {"-4": {1000: ("lookup", "local")} | capture,
                                             "-6": {1000: ("lookup", "local")} | exp})
                lockdown.remove(root)
                self.assertEqual(rules, {"-4": {1000: ("lookup", "local")}, "-6": {1000: ("lookup", "local")}})
                rules["-6"][99] = ("lookup", "123")
                with self.assertRaisesRegex(ValueError, "belongs to another service"):
                    lockdown.routing(root)

    def test_run_excluded_and_tunnel_json_parsing(self):
        self.assertTrue(run_excluded.excluded("5:net_cls:/mullvad-exclusions\n0::/user.slice\n"))
        self.assertTrue(run_excluded.excluded("0::/system.slice/mullvad-exclusions\n"))
        self.assertFalse(run_excluded.excluded("0::/system.slice/sing-box.service\n"))
        self.assertEqual(
            ipv6_mod.parse_tunnel_json('Warning: custom relay\n{\n  "state": "connected",\n  "details": {}\n}\n'),
            {"state": "connected", "details": {}},
        )
        self.assertIsNone(ipv6_mod.parse_tunnel_json("unavailable"))

    def test_dnsdist_separates_listeners_and_deduplicates_by_egress(self):
        dns_policy = load_script("network/dns_policy.py")
        one = {"protocol": "tls", "address": "192.0.2.1", "port": 853, "serverName": "dns.test"}
        two = {"protocol": "https", "address": "192.0.2.2", "port": 443, "serverName": "dns.test"}
        config = {"groups": {"cn": {"upstreams": [one, two]}, "global": {"upstreams": [one, two]}},
                  "routeFragments": {"00-defaults.json": {"final": "proxy"}}}
        model = compiler.compile_policy(config, include_connections=False)
        plan = dns_policy.plan_resolvers(config)
        self.assertEqual(set(plan["listeners"]), {("127.0.0.1", 5300), ("127.0.0.1", 5301),
                                                  ("127.0.0.1", 5302), ("::1", 5300), ("::1", 5302)})
        self.assertEqual(plan["aliases"], {"cn": "cn", "global": "cn"})
        tunneled = dns_policy.plan_resolvers(config | {"tunnelGroups": ["global"]})
        self.assertEqual((tunneled["aliases"], len(tunneled["transports"])), ({"cn": "cn", "global": "global"}, 2))

        config.update(fakeIP=True, controlPort=5309, controlKeyFile="/run/test/control.key",
                      ingressIPv4="169.254.53.53", ingressIPv6="fd53:53:53::53")
        plan4 = dns_policy.plan_resolvers(config, ipv4_only=True)
        rendered = dns_policy.render_dnsdist(config, model, plan4, ipv4_only=True)
        self.assertIn("127.0.0.1:5303", rendered)
        self.assertNotIn("fd53:53:53::53", rendered)
        for key in ("bootstrapPort", "clientPort", "allocPort", "controlPort"):
            with self.assertRaises(ValueError):
                dns_policy.plan_resolvers(config | {key: 5300})
        for invalid in ({"domain": "invalid"}, {"domain_suffix": ["BAD"]}, {"rule_set": ["internal"]}):
            with self.assertRaises(ValueError):
                dns_policy.fakeip_exclusions(invalid)

        six = one | {"address": "2001:db8::1"}
        with self.assertRaisesRegex(ValueError, "global"):
            dns_policy.plan_resolvers({"groups": {"global": {"upstreams": [six]}, "cn": {"upstreams": [one]}}}, ipv4_only=True)

    def test_excluded_dns_endpoints_resolve_catalog_or_numeric_ips(self):
        exclude = load_script("network/exclude.py")
        catalog = tomllib.loads((ROOT / "data/network/dns-upstreams.toml").read_text())
        custom = {"protocol": "tls", "address": "192.168.1.20", "port": 24003, "serverName": "dns.test.nix"}
        known = [*catalog["direct"], *catalog["proxy"], custom]
        for server in catalog["direct"] + catalog["proxy"]:
            self.assertEqual(exclude.parse_server(f"{server['protocol']}://{server['address']}", known), server)
            self.assertEqual(exclude.parse_server(f"{server['protocol']}://{server['serverName']}", known), server)
        self.assertEqual(exclude.parse_server("tls://dns.test.nix:24003", known), custom)
        self.assertEqual(exclude.parse_server("https://192.0.2.9:10443/custom", known),
                         {"protocol": "https", "address": "192.0.2.9", "serverName": "192.0.2.9", "port": 10443, "path": "/custom"})
        self.assertEqual(exclude.parse_server("tls://[2001:db8::1]:8853", known)["address"], "2001:db8::1")
        for value, protocol, port in (("192.0.2.1", "udp", 53), ("udp://192.0.2.1:5053", "udp", 5053),
                                      ("tcp://[2001:db8::2]", "tcp", 53)):
            parsed = exclude.parse_server(value, known)
            self.assertEqual((parsed["protocol"], parsed["port"]), (protocol, port))
        for value in ("", "http://1.1.1.1", "tls://1.1.1.1:0", "tcp://invalid", "tls://unknown.test", "tls://user@1.1.1.1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                exclude.parse_server(value, known)

    def test_boot_credentials_and_ipv4_only_assembly(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(runtime.os, "fchown") as fchown, \
             mock.patch.object(runtime.os, "chown"):
            root = Path(directory)
            key, secret, source = root / "dnsdist-control.key", root / "clash-secret", root / "external"
            runtime.ensure_credentials(root, 555, None)
            self.assertFalse(secret.exists())
            initial = key.read_text().strip()
            self.assertEqual(len(base64.b64decode(initial, validate=True)), 32)
            runtime.ensure_credentials(root, 555, source)
            generated = secret.read_text().strip()
            source.write_text("synthetic-token\n")
            runtime.ensure_credentials(root, 555, source)
            self.assertNotEqual(generated, "synthetic-token")
            self.assertEqual((key.read_text().strip(), secret.read_text().strip()), (initial, "synthetic-token"))
            self.assertEqual((key.stat().st_mode & 0o777, secret.stat().st_mode & 0o777), (0o640, 0o640))
            self.assertTrue(all(c.args[1:] == (0, 555) for c in fchown.call_args_list))

        base = {"_fakeIP": True, "dns": {"servers": []}, "outbounds": [],
                "route": {"rules": [{"inbound": ["alloc-in"], "action": "hijack-dns"}]},
                "endpoints": [{"tag": "transparent"}],
                "inbounds": [{"tag": "alloc-in"}, {"tag": "mixed"}, {"tag": "mixed-v6", "listen": "::1"}]}
        policy = {"connectionFragments": {"resolve.json": {"rules": [{"action": "resolve", "server": "dns-policy", "port": 853}]}}}
        config = renderer.address_family(runtime.assembler.assemble(base, policy, ipv4_only=True))
        self.assertEqual(config["route"]["rules"][0], {"ip_version": 6, "action": "reject", "method": "default"})
        self.assertEqual(config["route"]["rules"][-1]["strategy"], "ipv4_only")

    def test_remote_rule_set_checker_validates_compilation_and_reports_broken_sources(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        checker = load_script("network/check_rule_sets.py")
        self.assertEqual(checker.resolve_check_url("https://cdn.jsdelivr.net/gh/owner/repo@release/rules/docker.conf"),
                         "https://raw.githubusercontent.com/owner/repo/release/rules/docker.conf")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_json = json.dumps({"version": 3, "rules": [{"domain_suffix": ["example.com"],
                                                               "domain_regex": ["^api-[0-9]+\\.example\\.com$"]}]}).encode()
            src_file, srs_file = root / "sample.json", root / "sample.srs"
            src_file.write_bytes(source_json)
            subprocess.run(["sing-box", "rule-set", "compile", str(src_file), "--output", str(srs_file)], check=True)
            payloads = {"/domain.srs": (200, srs_file.read_bytes()), "/domain.json": (200, source_json),
                        "/domain.list": (200, b"DOMAIN-SUFFIX,example.com\n"), "/ip.list": (200, b"IP-CIDR,198.51.100.0/24\n"),
                        "/corrupt.srs": (200, b"not-valid-srs"), "/html.list": (200, b"<!doctype html><html></html>")}
            counts, lock = {}, threading.Lock()

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    with lock:
                        hit = counts[self.path] = counts.get(self.path, 0) + 1
                    code, body = ((403, b"Forbidden") if hit == 1 else (200, b"DOMAIN-SUFFIX,flaky.example.com\n")
                                  if self.path == "/flaky.list" else payloads.get(self.path, (404, b"Not Found")))
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args):
                    pass

            server = self.enterContext(serve(ThreadingHTTPServer(("127.0.0.1", 0), Handler)))
            base = f"http://127.0.0.1:{server.server_port}"
            valid = {
                "rule_set_defaults": {"type": "remote", "format": "binary"},
                "rules": [{"scope": "domain", "rule_set": ["bin-set", "src-set"], "action": "route", "outbound": "proxy"},
                          {"scope": "connection", "rule_set": ["ip-set"], "action": "route", "outbound": "direct"}],
                "rule_sets": {
                    "bin-set": {"url": f"{base}/domain.srs", "shadowrocket": [f"RULE-SET,{base}/flaky.list"]},
                    "src-set": {"url": f"{base}/domain.json", "format": "source", "shadowrocket": [f"RULE-SET,{base}/domain.list"]},
                    "ip-set": {"url": f"{base}/domain.srs", "shadowrocket": [f"RULE-SET,{base}/ip.list"]},
                },
            }
            passed = checker.check_catalog(valid, timeout=10, retry_delays=(0.05,))
            self.assertEqual((passed["failures"], passed["checked_targets"]), ([], 6))
            broken = {
                "rule_set_defaults": {"type": "remote", "format": "binary"},
                "rules": [{"scope": "domain", "rule_set": ["missing-set", "corrupt-set"], "action": "reject"}],
                "rule_sets": {"missing-set": {"url": f"{base}/missing.srs", "shadowrocket": [f"RULE-SET,{base}/html.list"]},
                              "corrupt-set": {"url": f"{base}/corrupt.srs", "shadowrocket": []}},
            }
            by_pair = {(i["tag"], i["client"]): i["error"] for i in checker.check_catalog(broken, timeout=10, retry_delays=(0.05,))["failures"]}
            self.assertIn("404", by_pair[("missing-set", "sing-box")])
            self.assertIn("HTML", by_pair[("missing-set", "shadowrocket")])
            self.assertIn("decompile failed", by_pair[("corrupt-set", "sing-box")])


@contextmanager
def nft_kernel():
    """Keep one isolated LKL ruleset across nftables transactions and inspections."""
    server = """
import json, sys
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
    def test_nix_built_rulesets_compile_and_persist_in_lkl_kernel(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        nft = self.enterContext(nft_kernel())
        no_ts, with_ts = Path(os.environ["VETO_RULES_NO_TS"]), Path(os.environ["VETO_RULES_TS"])

        def chain_policies():
            table = json.loads(nft("-j", "list", "table", "inet", boot_veto.TABLE).stdout)["nftables"]
            return {c["name"]: (c["hook"], c["prio"], c["policy"])
                    for item in table if (c := item.get("chain")) and "hook" in c}

        for mode, rules_dir, tailscale, expected_policy in (
            ("closed", no_ts, False, "drop"),
            ("lock", no_ts, False, "drop"),
            ("lock", with_ts, True, "drop"),
            ("protect", with_ts, True, "accept"),
            ("closed", with_ts, True, "drop"),
        ):
            with self.subTest(mode=mode, tailscale=tailscale):
                ruleset = boot_veto.apply(root, mode, rules_dir=rules_dir, runner=nft)
                self.assertEqual(boot_veto.current_mode(root), mode)
                nft_file, json_file = root / "veto-state.nft", root / "veto-state.json"
                self.assertEqual((nft_file.stat().st_mode & 0o777, json_file.stat().st_mode & 0o777), (0o600, 0o600))
                self.assertEqual(nft_file.read_text(), ruleset)
                self.assertEqual(chain_policies(), {name: (name, 5, expected_policy) for name in ("input", "output", "forward")})
                listed = nft("list", "table", "inet", boot_veto.TABLE).stdout
                if mode in {"closed", "lock"}:
                    self.assertIn("nd-neighbor-solicit", listed)
                    self.assertIn("mld2-listener-report", listed)
                if mode == "closed":
                    self.assertNotIn("wg0-mullvad", listed)
                if mode == "lock":
                    for token in ("0x00080000", "0x6d6f6c65", "0x6c6f636c", "0x00000f41", "wg0-mullvad", "10.67.0.1"):
                        self.assertIn(token, listed)
                    self.assertEqual("tailscale0" in listed, tailscale)

        boot_veto.apply(root, "protect", rules_dir=with_ts, runner=nft)
        nft("-f", "-", data=(with_ts / "closed.nft").read_text())
        self.assertEqual(chain_policies()["output"][2], "drop")
        self.assertEqual((boot_veto.restore(root / "missing", runner=nft), boot_veto.restore(root, runner=nft)), (False, True))
        self.assertEqual(chain_policies()["output"][2], "accept")
        def check_locked_restore(cmd, **_kw):
            self.assertEqual(cmd, ["/sbin/nft", "-f", str(root / "veto-state.nft")])
            with (root / ".veto.lock").open("a") as lk, self.assertRaises(BlockingIOError):
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with mock.patch.object(boot_veto.subprocess, "run", side_effect=check_locked_restore) as run_nft:
            self.assertEqual((boot_veto.restore(root, nft="/sbin/nft"), run_nft.call_count), (True, 1))

        with self.assertRaises(RuntimeError):
            boot_veto.apply(root, "lock", rules_dir=with_ts, runner=mock.Mock(side_effect=RuntimeError("nft failed")))
        self.assertEqual(boot_veto.current_mode(root), "protect")
        self.assertEqual((root / "veto-state.nft").read_text(), (with_ts / "protect.nft").read_text())

        self.assertTrue(boot_veto.downgrade_from_protect(root, rules_dir=with_ts, runner=nft))
        self.assertEqual((boot_veto.current_mode(root), chain_policies()["output"][2]), ("lock", "drop"))
        self.assertFalse(boot_veto.downgrade_from_protect(root, rules_dir=with_ts, runner=nft))
        boot_veto.apply(root, "closed", rules_dir=with_ts, runner=nft)
        self.assertFalse(boot_veto.downgrade_from_protect(root, rules_dir=with_ts, runner=nft))

    def test_dns_probe_and_reconcile_gate_protect_entry(self):
        with plain_server(Resolver("cn", 0)) as port:
            self.assertTrue(boot_veto.probe_dns_once("127.0.0.1", port, "cloudflare.com", timeout=1.0))
            for bad in ("nx.test", "sf.test", "nodata.test"):
                self.assertFalse(boot_veto.probe_dns_once("127.0.0.1", port, bad, timeout=1.0))
        self.assertFalse(boot_veto.probe_dns_once("127.0.0.1", 9, "cloudflare.com", timeout=0.2))

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        nft = self.enterContext(nft_kernel())
        rules_dir = Path(os.environ["VETO_RULES_TS"])
        underlay_path = root / "underlay.json"
        (root / "current").mkdir()
        (root / "current/provider.json").write_text("{}")
        boot_veto.policy_state.save(underlay_path, {"interface": "eth0", "ipv4": "192.0.2.2"})
        units = {u: "active" for u in boot_veto.CRITICAL_UNITS}
        tunnel, probe_ok = "connected", False

        def reconcile(require_protect=False, probe=None):
            return boot_veto.reconcile(
                root, rules_dir=rules_dir, underlay_path=underlay_path, require_protect=require_protect,
                timeout=0.05, poll_interval=0.01, runner=nft,
                unit_state_fn=lambda u: units[u], tunnel_state_fn=lambda: tunnel,
                probe_fn=probe or (lambda _domain, _dt: probe_ok),
            )

        self.assertEqual((reconcile(), boot_veto.current_mode(root)), ("lock", "lock"))
        with self.assertRaises(RuntimeError):
            reconcile(require_protect=True)
        probe_ok = True
        self.assertEqual((reconcile(require_protect=True), boot_veto.current_mode(root)), ("protect", "protect"))
        tunnel = "connecting"
        self.assertEqual(reconcile(), "lock")
        tunnel, probed, out = "connected", threading.Event(), []
        with boot_veto.policy_state.locked(root / ".veto.lock"):
            t = threading.Thread(target=lambda: out.append(reconcile(probe=lambda *_: (probed.set(), True)[1])))
            t.start()
            self.assertTrue(probed.wait(timeout=5))
            units["site-dns.service"] = "inactive"
        t.join(timeout=5)
        self.assertEqual((out, boot_veto.current_mode(root), reconcile()), (["lock"], "lock", "lock"))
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

            def run(*command, **_kwargs):
                elapsed = self.clock.monotonic()
                if command[0] == "systemctl":
                    service.append(command[1])
                    return
                if command[0] == "tailscale":
                    state = "Starting" if addresses and service and elapsed < 0.25 else backend
                    return SimpleNamespace(stdout=json.dumps({"BackendState": state, "TailscaleIPs": addresses}))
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
            transition(target, backend, addresses)
            self.assertEqual(self.clock.monotonic(), ready_at)
            self.wait_tunnel.assert_called_once_with()
            self.assertEqual((ipv6_mod.mode(self.root), ipv6_mod.state(self.root)["phase"]), (target, "ready"))

    def test_reconnection_timeout_keeps_the_rollback_family_guarded(self):
        with (mock.patch.object(ipv6_mod, "guard") as guard, mock.patch.object(ipv6_mod, "configure_family"),
              mock.patch.object(ipv6_mod, "tailscale_status", return_value=None),
              mock.patch.object(ipv6_mod, "tailscale_routed", return_value=True),
              self.assertRaisesRegex(RuntimeError, "Tailscale did not finish reconnecting")):
            ipv6_mod.transition(self.root, "on", lambda: None, lambda: True, tailscale=True)
        guard.assert_called_with("off", allow_loopback=False)
        state = ipv6_mod.state(self.root)
        self.assertEqual((state["phase"], state["failed_step"]), ("incomplete", "waiting for Tailscale"))

    def test_boot_mode_hotplug_transitions_and_guarded_underlay_rollback(self):
        sysctl, net_dir = self.root / "sysctl", self.root / "net"

        def link(name, value, *, physical=False):
            (sysctl / name).mkdir(parents=True)
            (sysctl / name / "disable_ipv6").write_text(value)
            if physical:
                (net_dir / name / "device").mkdir(parents=True)

        for name, val, phys in (("all", "1", False), ("default", "1", False), ("lo", "1", False),
                                ("eth0", "1", True), ("tailscale0", "0", False)):
            link(name, val, physical=phys)
        self.enterContext(mock.patch.object(ipv6_mod, "NET", net_dir))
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
        link("wlan0", "1", physical=True)
        link("veth0", "0")
        connected.extend(["wlan0", "veth0"])
        reapplied.clear()
        ipv6_mod.reconcile(self.root)
        ipv6_mod.reconcile(self.root)
        self.assertEqual(reapplied, ["wlan0"])

        for target, guard_state in (("on", "inactive"), ("off", "active"), ("underlay", "underlay")):
            dad.reset_mock()
            ipv6_mod.transition(self.root, target, lambda: None, apply_policy)
            self.assertEqual((ipv6_mod.guard_status(), status()), (guard_state, 0))
            observe.assert_called_with(target != "on")
            self.assertEqual(dad.called, target != "off")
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
        self.previous, self.stage = self.root / "generation-1", self.root / "generation-2"
        self.manifest = {runtime.PROXY: {"provider.json": "unchanged"}}
        for generation in (self.previous, self.stage):
            generation.mkdir()
            (generation / "provider.json").write_text("{}")
            runtime.policy_state.save(generation / "activation.json", self.manifest)
            runtime.policy_state.save(generation / "listeners.json", {runtime.PROXY: []})
        runtime.publish(self.root, self.previous)
        observed = self.root / "underlay.json"
        for path in (observed, self.root / "active-underlay.json"):
            runtime.policy_state.save(path, {"interface": "eth0", "ipv4": "192.0.2.2"})
        self.main_pid, self.n_restarts, self.operations = 123, 1, []
        self.enterContext(mock.patch.object(runtime.underlay, "STATE", observed))
        self.enterContext(mock.patch.object(runtime.ipv6, "tunnel_state", return_value="connected"))
        self.enterContext(mock.patch.object(runtime, "command", side_effect=self.systemctl))
        self.clock = self.enterContext(mock.patch.object(runtime, "time"))
        self.clock.monotonic.side_effect = count().__next__

    def systemctl(self, program, action, *args, **_kwargs):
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
        checks.expect(not self.operations, "restart", self.operations)

    def test_apply_rejects_new_restart_of_kept_or_replaced_proxy(self):
        for initial_pid, expected_ops, expected_restarts in ((123, [], 2), (0, ["stop", "reset-failed", "start"], 1)):
            self.main_pid, self.n_restarts, self.operations = initial_pid, 1, []
            runtime.publish(self.root, self.previous)

            def auto_restart(_delay):
                self.main_pid += 1
                self.n_restarts += 1
                self.clock.sleep.side_effect = None

            self.clock.sleep.side_effect = auto_restart
            with self.assertRaisesRegex(ValueError, r"sing-box\.service failed during policy activation"):
                self.apply()
            self.assertEqual((self.root / "current").resolve(), self.previous)
            self.assertEqual((self.operations, self.n_restarts), (expected_ops, expected_restarts))

    def test_apply_starts_inactive_enabled_dns_unit_and_restores_prior_state_on_rollback(self):
        dns_unit = "site-dns.service"
        manifest = {runtime.PROXY: {"provider.json": "unchanged"}, dns_unit: {"dnsdist.conf": "unchanged"}}
        for generation in (self.previous, self.stage):
            runtime.policy_state.save(generation / "activation.json", manifest)
            runtime.policy_state.save(generation / "listeners.json", {runtime.PROXY: [], dns_unit: []})
        unit_states = {runtime.PROXY: {"ActiveState": "active", "MainPID": "123", "NRestarts": "0"},
                       dns_unit: {"ActiveState": "inactive", "MainPID": "0", "NRestarts": "0"}}
        actions, fail_proxy_ready = [], True

        def run_units(program, action, *args, **_kwargs):
            if action == "show":
                unit = args[-1]
                if "ExecMainStatus" in args[0]:
                    actions.append(("probe", unit))
                info = unit_states[unit] | {"Result": "success", "ExecMainStatus": "0"}
                keys = args[0].removeprefix("--property=").split(",")
                return subprocess.CompletedProcess((program, action, *args), 0,
                                                   "\n".join(info[k] if "--value" in args else f"{k}={info[k]}" for k in keys).encode())
            actions.append((action, *args))
            for unit in args:
                if unit in unit_states:
                    unit_states[unit].update({"stop": {"ActiveState": "inactive", "MainPID": "0"},
                                              "reset-failed": {"NRestarts": "0"},
                                              "start": {"ActiveState": "active", "MainPID": "321"}}.get(action, {}))
            return subprocess.CompletedProcess((program, action, *args), 0, b"")

        def crash_once(_delay):
            nonlocal fail_proxy_ready
            if fail_proxy_ready and actions[-1] == ("probe", runtime.PROXY):
                fail_proxy_ready = False
                unit_states[runtime.PROXY]["ActiveState"] = "failed"

        self.clock.sleep.side_effect = crash_once
        with mock.patch.object(runtime, "command", side_effect=run_units):
            with self.assertRaisesRegex(ValueError, r"sing-box\.service failed during policy activation"):
                runtime.activate(SimpleNamespace(root=self.root, action="apply"), self.stage, manifest)
            self.assertEqual(((self.root / "current").resolve(), unit_states[dns_unit]["ActiveState"]), (self.previous, "inactive"))
            actions.clear()
            unit_states[runtime.PROXY]["ActiveState"] = "active"
            runtime.activate(SimpleNamespace(root=self.root, action="apply"), self.stage, manifest)
            self.assertEqual(((self.root / "current").resolve(), unit_states[dns_unit]["ActiveState"]), (self.stage, "active"))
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
        self.enterContext(mock.patch.object(boot_veto, "VETO_DIR", Path(os.environ["VETO_RULES_TS"])))
        self.enterContext(mock.patch.object(os, "geteuid", return_value=0))
        self.save("net-config.json", {"runtimeConfig": str(self.runtime_config), "runtimeCommand": "/store/command",
                                      "excludeScript": "/store/exclude.py",
                                      "excludePolicy": str(self.root / "exclude.json"), "dnsClient": "/store/client.conf",
                                      "systemctl": "systemctl", "resolvectl": "resolvectl", "journalctl": "journalctl",
                                      "tail": "tail", "curl": "curl"})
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
        self.groups = {"proxy": {"exits": ["edge", "west"]}, "ai": "proxy", "video": {"exits": ["west"]}}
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

    def clash_server(self, extra_connections=()):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                calls.append((self.path, self.headers["Authorization"]))
                proxies = {"proxy": {"now": "自动 · edge"}, "自动 · edge": {"now": "node"},
                           "node": {"history": [{"delay": 99}, {"delay": 18}]},
                           "video": {"now": "private.test"}, "private.test": {"history": [{"delay": 0}]}}
                connections = [{"id": "1", "metadata": {"host": "Search.test", "destinationIP": "192.0.2.1",
                                                        "destinationPort": "443"},
                                "rule": "Domain", "rulePayload": "example", "chains": ["east", "auto"],
                                "upload": 30, "download": 100}, *extra_connections]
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
        with self.snapshot.open() as old:
            self.assertTrue(public.refresh(self.root, clash_port=port))
            self.assertNotEqual(os.fstat(old.fileno()).st_ino, self.snapshot.stat().st_ino)
            self.assertIsNone(json.load(old)["issue"])
        self.assertEqual(calls, [("/proxies", "Bearer synthetic-bearer-token")])
        self.assertEqual(self.snapshot.stat().st_mode & 0o777, 0o644)
        raw = self.snapshot.read_text()
        for sensitive in ("private.test", "not-public", "private-link-data", "synthetic-bearer-token", "private-log-body"):
            self.assertNotIn(sensitive, raw)
        data = json.loads(raw)
        self.assertEqual(data["suggested_action"], "net check")
        expected = {"active": "自动 · edge", "latency_ms": 18, "pinned": "edge", "target": "proxy", "exits": ["edge", "west"]}
        for alias in ("ai", "proxy", "extra"):
            self.assertEqual(data["purposes"][alias], expected)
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
                result = json.loads(self.cli("status", "--waybar")[0])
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
            self.assertIn("root privileges required", self.cli("lock", code=1)[1])
            probe.return_value.returncode = 0
            self.cli("check")
            run.assert_called_once_with(net.SUDO, ["sudo", "-n", "--", "/store/net", "check"])
            tty.return_value = True
            self.cli("ipv6", "off")
            run.assert_called_with(net.SUDO, ["sudo", "--", "/store/net", "ipv6", "off"])
            self.cli("direct", "--", "echo", "ok")
            self.assertEqual(run.call_args.args[1][-3:], ["--", "echo", "ok"])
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
            self.assertIn("expected inactive", self.cli("status")[0])
            for args in (["check"], ["apply"], ["ipv6"], ["ipv6", "on"], ["ipv6", "off"], ["ipv6", "underlay"]):
                for code in (0, 1):
                    command.return_value.returncode = code
                    self.cli(*args, code=code)
                    command.assert_called_with(["/store/command", *(["ipv6", "status"] if args == ["ipv6"] else args)])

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
        table, _ = net.connection_table([{"metadata": {}, "id": "abc", "upload": 250, "download": 350}], "", {"abc": (50, 100)}, 2)
        self.assertRegex(table, r"100\s+125$")

    def test_exit_authorization_aliases_and_atomic_rollback(self):
        observed = []

        def apply(command, **_kwargs):
            if command[-1] == "apply":
                observed.append(json.loads(self.pins.read_bytes()))
                self.assertEqual(self.pins.stat().st_mode & 0o777, 0o600)

        with mock.patch.object(subprocess, "run", side_effect=apply):
            self.cli("exit", "set", "unknown", "edge", code=2)
            self.cli("exit", "set", "video", "edge", code=2)
            self.cli("exit", "set", "proxy", "edge")
            self.cli("exit", "set", "ai", "west")
            self.assertIn("pinned=west", self.cli("exit")[0])
            self.cli("exit", "set", "video", "west")
            self.cli("exit", "reset", "ai")
            self.cli("exit", "reset", "all")
        self.assertEqual(observed, [{"proxy": "edge"}, {"proxy": "west"}, {"proxy": "west", "video": "west"},
                                    {"video": "west"}, {}])
        for old in (b'{ "proxy" : "edge" }\n', None):
            self.pins.write_bytes(old) if old else self.pins.unlink(missing_ok=True)
            with mock.patch.object(subprocess, "run", side_effect=[subprocess.CalledProcessError(1, "apply"), None]) as run:
                self.cli("exit", "set", "ai", "west", code=1)
                run.assert_called_with(["/store/command", "refresh-status"], check=False)
            self.assertEqual(self.pins.read_bytes() if self.pins.exists() else None, old)

    def test_trace_compares_dns_views_and_probes_socks5h_and_clash(self):
        import net_trace
        self.clash_server([{"id": "2", "metadata": {"host": "hello.test", "destinationIP": "192.0.2.11", "destinationPort": "8080"},
                            "rule": "domain=hello.test => route(video)", "rulePayload": "", "chains": ["west", "video"],
                            "upload": 0, "download": 0}])
        client, queries = self.enterContext(dns_server("198.18.0.10", "2001:2::10"))
        front, real = self.enterContext(dns_server("192.0.2.11", "2001:db8::11"))
        mixed, calls = self.enterContext(socks_server([], [8080]))
        network = {"inbounds": [{"tag": "mixed", "listen_port": mixed}],
                   "dns": {"servers": [{"tag": "dns-client", "server_port": client},
                                       {"tag": "dns-policy", "server_port": front}]}}
        self.save("current/network.json", network)
        self.save("current/ipv6-mode.json", {"ipv4_only": False})
        text, _ = self.cli("trace", "--connect", "http://HELLO.test:8080/path")
        for part in ("FakeIP=allocated", "198.18.0.10 TTL=", "192.0.2.11 TTL=", "2001:2::10", "2001:db8::11",
                     "SOCKS5h", "route(video)", "west → video"):
            self.assertIn(part, text)
        self.assertEqual(calls, [("hello.test", 8080)])
        self.assertEqual(queries, [("hello.test", 1), ("hello.test", 28)])
        self.assertEqual(real, queries)

        self.save("current/ipv6-mode.json", {"ipv4_only": True})
        self.save("current/network.json", network | {"dns": {"servers": [{"tag": "dns-client", "server_port": front},
                                                                         {"tag": "dns-policy", "server_port": front}]}})
        excluded_text = self.cli("trace", "resolver.test")[0]
        self.assertIn("FakeIP=excluded", excluded_text)
        self.assertNotIn("AAAA", excluded_text)

        nx_port = self.enterContext(plain_server(Resolver("cn", 0)))
        self.save("current/network.json", network | {"dns": {"servers": [{"tag": "dns-client", "server_port": nx_port},
                                                                         {"tag": "dns-policy", "server_port": nx_port}]}})
        self.assertIn("FakeIP=none", self.cli("trace", "nx.test")[0])

        count_before = len(real)
        self.assertIn("IP literal  FakeIP=none", self.cli("trace", "192.0.2.10")[0])
        self.assertEqual(len(real), count_before)
        self.assertIn("CONNECT failed", self.cli("trace", "--connect", "192.0.2.10:81", code=1)[1])
        self.assertEqual(net_trace.parse_target("[2001:db8::11]:80"), ("", "2001:db8::11", 80))
        self.assertEqual(net_trace.parse_target("https://example.org"), ("https", "example.org", 443))

    def test_dns_status_and_flush(self):
        self.save("dns.json", ["tls://override.test"])
        result = ("SRV|cn|one|1|https|192.0.2.1:443|UP|100|0\nSRV|cn|two|2|tls|192.0.2.2:853|DOWN|7|2\n"
                  "POOL|cn|4|3|1|2\nPOOL|global|0|0|0|0\n")
        with mock.patch.object(subprocess, "run") as run:
            run.return_value.stdout = result
            text, _ = self.cli("dns")
            for part in ("order=1 DoH 192.0.2.1:443", "DOWN", "UP", "order=2 DoT", "entries=4", "75.0%", "failovers=2", "tls://override.test"):
                self.assertIn(part, text)
            run.return_value.stdout, run.return_value.returncode = "4\n", 0
            self.assertIn("expunged 4 entries", self.cli("dns", "flush")[0])
            run.assert_called_with(["resolvectl", "flush-caches"], check=True)
            run.return_value.returncode = 3
            self.cli("dns", "flush")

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
            self.assertIn(net.DAEMON_LOG, popen.call_args.args[0])
            popen.return_value.terminate.assert_called_once()
            self.cli("logs", "--lines", "5")
            run.assert_called_with(["tail", "-n", "5", net.DAEMON_LOG], check=True)

    def test_check_apply_diff_and_sanitized_prepare_failure(self):
        previous, candidate = self.current, self.root / "generation-next"
        candidate.mkdir()
        for path, name in ((previous, "direct"), (candidate, "proxy")):
            model = compiler.compile_policy({"routeFragments": {"10.json": {"final": name, "rules": [{"domain": "one.test", "outbound": name}]}}})
            runtime.policy_state.save(path / "summary.json", model["summary"])
        for action, label in (("check", "Validated"), ("apply", "Applied")):
            if action == "apply":
                runtime.publish(self.root, candidate)
            with redirect_stdout(io.StringIO()) as output:
                runtime.show_policy(SimpleNamespace(root=self.root, action=action, sing_box=True),
                                    candidate, previous if action == "apply" else None)
            for marker in (label, "10.json (declarative)", "- 10.json/rules/0 -> direct", "+ 10.json/rules/0 -> proxy"):
                self.assertIn(marker, output.getvalue())

        args = SimpleNamespace(root=self.root, group="network", ipv4_only=False,
                               config=self.config, prepare_command="prepare", action="check")
        message = b"ValueError: 05-bad.json/rules/2: unknown rule_set tag password=private-fixture\n"
        failure = subprocess.CalledProcessError(1, "prepare", b"private stdout\n", message)
        with (mock.patch.object(runtime.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=42)),
              mock.patch.object(runtime.os, "chown"), mock.patch.object(runtime, "stage_inputs"),
              mock.patch.object(runtime, "command", side_effect=failure), redirect_stderr(io.StringIO()) as diagnostics):
            with self.assertRaisesRegex(ValueError, "Candidate validation failed"):
                runtime.validate_candidate(args, self.root / "candidate")
        self.assertEqual((self.root / "last-prepare.log").stat().st_mode & 0o777, 0o600)
        self.assertIn("05-bad.json/rules/2: unknown rule_set tag", diagnostics.getvalue())
        self.assertNotIn("private", diagnostics.getvalue())

    def test_bash_completion_uses_jq_public_exits_and_delegates_command(self):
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
        self.assertEqual(complete("exit", "reset", ""), ["ai", "extra", "proxy", "all"])
        self.assertNotIn("--dns", complete("direct", "--"))
        self.assertEqual(complete("direct", "--", "ec"), ["delegated-3"])
        self.assertEqual(complete("direct", "curl", "a"), ["delegated-2"])
        self.assertEqual(complete("logs", "--l"), ["--lines"])
        self.assertEqual(complete("ipv6", "und"), ["underlay"])
        self.snapshot.unlink()
        self.assertIn("proxy", complete("watch", ""))


if __name__ == "__main__":
    checks.run_tests("policy")
