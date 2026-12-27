#!/usr/bin/env python3
"""Black-box tests of dnsdist classification, cache ownership and sequential retry."""
import argparse
import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import tomllib

import dns.message
import dns.rcode

from tests.upgrade import checks
from tests.fixtures.dns_fixture import Resolver, certificate, encrypted_server, plain_server
from tests.fixtures.network_fixture import PortReservations, TCP, UDP
from tests.fixtures.dns_stack import control, marker, processes, query, running, status
from tests.support import ROOT, load_script

net = load_script("network/net_cli.py")
exclude = load_script("network/exclude.py")


class Upstream(Resolver):
    offline = False

    def response(self, wire):
        if self.offline:
            raise OSError("fixture backend unavailable")
        return super().response(wire)


def calls(resolver, name):
    return [call for call in resolver.calls if call["name"] == name.lower() + "."]


def test_retry(front, resolvers):
    def branches(name):
        return [len(calls(resolver, name)) for resolver in resolvers]

    for tcp in (False, True):
        for prefix in ("healthy", "nx", "nodata", "sf", "refused", "formerr", "badvers", "allfail", "timeout"):
            name = f"{prefix}.{tcp}.cn.test".lower()
            gate = (threading.Event(), threading.Event())
            if prefix == "timeout":
                resolvers[0].gates[name + "."] = gate
            try:
                reply = query(front, name, tcp=tcp)
            finally:
                gate[1].set()
            expected = [1, 0, 0, 0]
            if prefix == "nx":
                assert reply.rcode() == dns.rcode.NXDOMAIN
            elif prefix == "nodata":
                assert reply.rcode() == dns.rcode.NOERROR and not reply.answer
            elif prefix == "allfail":
                expected[1] = 1
                assert reply.rcode() == dns.rcode.SERVFAIL
            else:
                if prefix != "healthy":
                    expected[1] = 1
                answer = "192.0.2.11" if prefix == "healthy" else "192.0.2.12"
                assert marker(reply) == answer, (name, reply)
                assert marker(query(front, name, tcp=tcp)) == answer
            checks.expect(branches(name) == expected, "cache", (name, branches(name)))
            for resolver in resolvers:
                for call in calls(resolver, name):
                    assert call["ecs"] == ["ECS 0.0.0.0/0 scope/0"], (name, call)
    name = "both-timeout.cn.test"
    gate = (threading.Event(), threading.Event())
    for resolver in resolvers[:2]:
        resolver.gates[name + "."] = gate
    try:
        assert query(front, name, timeout=10).rcode() == dns.rcode.SERVFAIL
        assert branches(name) == [1, 1, 0, 0]
    finally:
        gate[1].set()


def test_local(config, all_resolvers, allocator):
    front, client, bootstrap = (config[k] for k in ("frontPort", "clientPort", "bootstrapPort"))
    for port in (front, bootstrap, client):
        for name in ("private.home.arpa", "1.0.0.10.in-addr.arpa", "blocked.test", "sub.blocked.test"):
            for kind in ("A", "AAAA", "HTTPS", "SVCB", "TXT", "PTR"):
                assert query(port, name, kind).rcode() == dns.rcode.NXDOMAIN
            assert not any(calls(r, name) for r in all_resolvers), name
        for zone in ("18.198.in-addr.arpa", "19.198.in-addr.arpa", "0.0.0.0.2.0.0.0.1.0.0.2.ip6.arpa"):
            name = "1.0." + zone
            assert query(port, name, "PTR").rcode() == dns.rcode.NXDOMAIN
            assert not any(calls(r, name) for r in all_resolvers), name
        for kind in ("HTTPS", "SVCB"):
            for name in ("empty.cn.test", "empty.test", "empty.ts.net"):
                reply = query(port, name, kind)
                assert reply.rcode() == dns.rcode.NOERROR and not reply.answer
                assert not any(calls(r, name) for r in all_resolvers), name
        assert marker(query(port, "machine.ts.net")) == "192.0.2.33"
        assert query(port, "ecs.cn.test", ecs=True).rcode() == dns.rcode.REFUSED
        assert not any(calls(r, "ecs.cn.test") for r in all_resolvers)

    for kind, real, fake in (("A", "192.0.2.22", "198.18.0.5"), ("AAAA", "2001:db8::22", "2001:2::5")):
        name = f"client-{kind}.test"
        for tcp in (True, False):
            for _ in range(2):
                reply = query(client, name, kind, tcp=tcp)
                assert marker(reply) == fake and 1 <= reply.answer[0].ttl <= 5
        assert len(calls(allocator, name)) == 4
        assert not any(calls(r, name) for r in all_resolvers if r is not allocator)
        reply = query(front, name, kind)
        assert marker(reply) == real and reply.answer[0].ttl > 5
    assert marker(query(client, "v6-source.test", address="::1")) == allocator.ipv4
    assert marker(query(front, "dual.cn.test", "AAAA", address="::1")) == "2001:db8::11"
    for name in ("real.test", "child.real.cn.test", "tailscale.com", "control.tailscale.io", "host.lan", "localhost"):
        expected = "192.0.2.11" if name.endswith("cn.test") else "192.0.2.22"
        assert marker(query(client, name)) == expected, name
        assert not calls(allocator, name)
    for kind in ("TXT", "MX", "SRV"):
        reply = query(client, "records.cn.test", kind)
        assert reply.rcode() == 0 and bool(reply.answer) == (kind != "SRV")
    assert not calls(allocator, "records.cn.test")
    assert marker(query(front, "isolation.test")) == "192.0.2.22"
    assert marker(query(bootstrap, "isolation.test")) == "192.0.2.11"


def test_excluded(args, root, known, cert, upstreams):
    # Resolve the DoT endpoint via a numeric bootstrap, preserving its TLS name.
    bootstrap = Resolver("bootstrap", 1)
    bootstrap.ipv4 = "127.0.0.1"
    with plain_server(bootstrap) as bootstrap_port, PortReservations() as ports:
        port = ports.reserve(TCP, UDP)
        policy = {"knownUpstreams": known, "tailnet": True,
                  "bootstrap": [f"127.0.0.1:{bootstrap_port}"]}
        upstream = f"tls://resolver.test:{upstreams[2]['port']}"
        config = exclude.resolver_config(policy, "127.0.0.1", [upstream], str(cert), port)
        assert calls(bootstrap, "resolver.test")
        (root / "dnsdist.conf").write_text(config)
        with running(args.dnsdist, root, [port], ports):
            assert marker(query(port, "excluded.test")) == "192.0.2.13"
        policy["bootstrap"] = [f"tcp://127.0.0.1:{bootstrap_port}"]
        assert exclude.bootstrap_address(policy, "another.test", str(cert)) == "127.0.0.1"
        assert calls(bootstrap, "another.test")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dnsdist", required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="dns-contract-") as directory, contextlib.ExitStack() as stack:
        root = Path(directory)
        key, cert = certificate(root)
        catalog = tomllib.loads((ROOT / "data/network/dns-upstreams.toml").read_text())
        resolvers, groups = {}, {}
        for group, source in (("cn", "direct"), ("global", "proxy")):
            groups[group] = {"upstreams": []}
            resolvers[group] = []
            assert [u["protocol"] for u in catalog[source]] == ["https", "https", "tls", "tls"]
            for branch, upstream in enumerate(catalog[source]):
                protocol = upstream["protocol"]
                resolver = Upstream(group, branch)
                resolver.ipv4 = f"192.0.2.{(11 if group == 'cn' else 22) + branch}"
                port = stack.enter_context(encrypted_server(resolver, protocol, key, cert))
                groups[group]["upstreams"].append({"protocol": protocol, "address": "127.0.0.1",
                                                    "port": port, "serverName": "resolver.test"})
                resolvers[group].append(resolver)
        tailnet = Resolver("tailnet", 0)
        tailnet.ipv4 = "192.0.2.33"
        tailnet_port = stack.enter_context(plain_server(tailnet))
        allocator = Resolver("allocator", 1)
        allocator.ipv4, allocator.ipv6 = "198.18.0.5", "2001:2::5"
        ports = stack.enter_context(PortReservations())
        config = {"groups": groups, "caStore": str(cert),
                  "tailnetUpstream": {"address": "127.0.0.1", "port": tailnet_port},
                  "frontPort": ports.reserve(TCP, UDP, ipv6=True), "bootstrapPort": ports.reserve(TCP, UDP),
                  **control(root, ports),
                  "clientPort": ports.reserve(TCP, UDP, ipv6=True),
                  "fakeIP": True, "allocPort": stack.enter_context(plain_server(allocator)),
                  "fakeip_exclusions": {"domain": ["real.test"], "domain_suffix": ["real.cn.test"]},
                  "routeFragments": {
                      "00-defaults.json": {"final": "proxy"},
                      "10-tailnet.json": {"rules": [{"domain_suffix": "ts.net", "outbound": "tailnet"}]},
                      "20-private.json": {"rules": [{"domain_suffix": ["home.arpa", "10.in-addr.arpa"], "outbound": "private"}]},
                      "40-explicit.json": {"rules": [
                          {"domain": "override.example.test", "outbound": "direct"},
                          {"domain_regex": r"^foo-\d+\.test$", "outbound": "direct"},
                          {"domain_regex": r"regex-over-exact\.test", "outbound": "proxy"},
                          {"domain_regex": r"ordered-\d+\.test", "outbound": "proxy"},
                          {"domain_regex": r"ordered-.*\.test", "outbound": "direct"},
                          {"domain": ["api.other.test", "regex-over-exact.test"], "outbound": "direct"},
                          {"domain_suffix": "deep.nested.example.test", "outbound": "proxy"},
                          {"domain_suffix": "nested.example.test", "outbound": "direct"},
                          {"domain_suffix": "example.test", "outbound": "proxy"},
                          {"domain_suffix": "blocked.test", "action": "reject"},
                      ]},
                      "50-sets.json": {
                          "rules": [{"rule_set": "domestic", "outbound": "direct"}],
                          "rule_set": [{"type": "inline", "tag": "domestic", "rules": [
                              {"domain_suffix": ".subdomain.test"}, {"domain": "in-set.test"}]}],
                      },
                      "80-cn.json": {"rules": [{"domain_suffix": "cn.test", "outbound": "direct"}]},
                  }}
        port = config["frontPort"]
        first = root / "first"
        with processes(args, config, first, reservations=ports):
            test_retry(port, resolvers["cn"])
            test_local(config, resolvers["cn"] + resolvers["global"] + [tailnet, allocator], allocator)
            assert {call["type"] for call in calls(resolvers["cn"][0], "records.cn.test")} == {15, 16, 33}
            cases = {"foo-123.test": 11, "FOO-234.TEST.": 11, "foo-abc.test": 22,
                     "www.foo-123.test": 22, "foox123.test": 22, "ordered-123.test": 22,
                     "override.example.test": 11, "www.example.test": 22,
                     "a.nested.example.test": 11, "a.deep.nested.example.test": 22,
                     "api.other.test": 11, "apixother.test": 22}
            cases.update({"regex-over-exact.test": 22, "subdomain.test": 22,
                          "a.subdomain.test": 11, "in-set.test": 11})
            for tcp in (False, True):
                for domain, expected in cases.items():
                    assert marker(query(port, domain, tcp=tcp)) == f"192.0.2.{expected}", domain
            large_reply = query(port, "large.cn.test", "TXT", tcp=True)
            assert large_reply.answer[0][0].strings == (b"x" * 200,) * 200
            servers, pools = status(args, first)
            assert len(servers) == 8 and set(pools) == {"cn", "global"}
            for i, upstream in enumerate(groups["cn"]["upstreams"]):
                assert servers["cn", i + 1][:4] == (
                    f"dns-cn-{i}", upstream["protocol"], f"127.0.0.1:{upstream['port']}", "UP")
            entries, hits, misses, retries = pools["cn"]
            assert entries > 0 and hits > 0 and misses > 0 and retries == 13, pools
            client = root / "dnsdist-client.conf"
            client.write_text(
                f"local keyFile = assert(io.open('{config['controlKeyFile']}', 'r'))\n"
                "setKey(assert(keyFile:read('*l')))\nkeyFile:close()\n"
                f"controlSocket('127.0.0.1:{config['controlPort']}')\n"
            )
            direct = root / "exclude.json"
            direct.write_text(json.dumps({"state": str(root), "upstreams": ["tls://resolver.test"]}))
            cli = {"dnsdist": args.dnsdist, "dnsClient": str(client), "excludePolicy": str(direct),
                   "systemctl": "false"}
            with contextlib.redirect_stdout(io.StringIO()) as report:
                assert net.dns("status", cli) == 0
                assert net.dns("flush", cli) == 0
            expected_count = sum(stats[0] for stats in pools.values())
            for marker_text in ("DoH", "DoT", "failovers=13", "hit-rate=", "tls://resolver.test",
                                f"expunged {expected_count} entries"):
                assert marker_text in report.getvalue(), report.getvalue()
            assert all(stats[0] == 0 for stats in status(args, first)[1].values())
            assert marker(query(port, "healthy.false.cn.test")) == "192.0.2.11"
            assert len(calls(resolvers["cn"][0], "healthy.false.cn.test")) == 2

            primary = resolvers["global"][0]
            primary.offline = True
            deadline = time.monotonic() + 15
            for index in range(4):
                assert query(port, f"failure-{index}.test").rcode() == dns.rcode.NOERROR
            while status(args, first)[0]["global", 1][3] != "DOWN":
                assert time.monotonic() < deadline, "lazy health check did not mark dead DoH DOWN"
                time.sleep(0.2)
            assert marker(query(port, "post-failure.test")) == "192.0.2.23"
            primary.offline = False

        config["routeFragments"]["05-local.json"] = {"rules": [{"domain": "isolation.test", "outbound": "direct"}]}
        groups["cn"]["ecs4"] = "198.51.100.0/24"
        groups["global"]["ecs4"] = "203.0.113.0/24"
        groups["cn"]["upstreams"][0]["serverName"] = "wrong.test"
        with processes(args, config, root / "changed", ipv4_only=True):
            for listener in (port, config["bootstrapPort"], config["clientPort"]):
                reply = query(listener, "v4-only.test", "AAAA")
                assert reply.rcode() == 0 and not reply.answer
                assert query(listener, "blocked.test", "AAAA").rcode() == dns.rcode.NXDOMAIN
            assert not calls(allocator, "v4-only.test")
            assert marker(query(port, "isolation.test")) == "192.0.2.12"
            assert marker(query(port, "tls.cn.test")) == "192.0.2.12"
            assert not calls(resolvers["cn"][0], "tls.cn.test")
            assert calls(resolvers["cn"][1], "tls.cn.test")[0]["ecs"] == ["ECS 198.51.100.0/24 scope/0"]
            for _ in range(2):
                assert marker(query(port, "sf.prefix.test")) == "192.0.2.23"
            for resolver in resolvers["global"][:2]:
                requests = calls(resolver, "sf.prefix.test")
                assert len(requests) == 1 and requests[0]["ecs"] == ["ECS 203.0.113.0/24 scope/0"]
            assert query(port, "large.cn.test", "TXT", tcp=True).answer == large_reply.answer
        test_excluded(args, root, catalog["direct"] + catalog["proxy"], cert, groups["cn"]["upstreams"])
        print(json.dumps({"success": True, "scope": "dnsdist, DoT/DoH, sequential failover, cache, FakeIP and exclusions"}))


if __name__ == "__main__":
    main()
    checks.complete("dns")
