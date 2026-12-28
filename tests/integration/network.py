#!/usr/bin/env python3
"""Real DNS and FakeIP through the shipped proxy, with observable egress paths."""
import argparse
import contextlib
import copy
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import ipaddress
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from types import SimpleNamespace
from unittest import mock
import urllib.request

import dns.message

from tests.upgrade import checks
from tests.fixtures.dns_fixture import Resolver, certificate, encrypted_server
from tests.fixtures.network_fixture import (
    PortReservations, TCP, UDP, TCPServer6, http_server, socks_server, socks_http, serve, serve_pair,
    proxy_process, read_exact, socks_handshake,
)


from tests.support import load_script
from tests.fixtures import dns_stack as dns_test

trace = load_script("network/net_trace.py")
public = load_script("network/public_status.py")
compiler = load_script("network/dns_policy.py")
assembler = load_script("network/assemble.py")
renderer = load_script("network/render.py")


def reserve_listeners(stack, policy, base, *, ipv4_only=False):
    dns_ports = stack.enter_context(PortReservations())
    proxy_ports = stack.enter_context(PortReservations())
    front = dns_ports.reserve(TCP, UDP, ipv6=not ipv4_only)
    bootstrap = dns_ports.reserve(TCP, UDP)
    client = dns_ports.reserve(TCP, UDP, ipv6=not ipv4_only)
    alloc = proxy_ports.reserve(TCP, UDP)
    mixed = proxy_ports.reserve(address="0.0.0.0", ipv6=not ipv4_only)
    policy.update(frontPort=front, bootstrapPort=bootstrap, clientPort=client, allocPort=alloc,
                  fakeIP=base["_fakeIP"])
    by_tag = {"dns-policy": front, "dns-bootstrap": bootstrap, "dns-client": client}
    for server in base["dns"]["servers"]:
        if server["type"] == "tcp":
            server["server_port"] = by_tag[server["tag"]]
    for inbound in base["inbounds"]:
        inbound["listen_port"] = alloc if inbound["tag"] == "alloc-in" else mixed
    return dns_ports, proxy_ports, front, mixed


def wait_for_tunnels(front):
    # On boot dnsdist's first health checks precede the sing-box transports.
    deadline = time.monotonic() + 15
    while not dns_test.query(front, "ready.proxy.test").answer:
        assert time.monotonic() < deadline, "encrypted DNS tunnels did not recover after sing-box started"
        time.sleep(0.1)


def hijacked_query(mixed, name):
    """Send DNS over TCP to a public destination through the mixed inbound."""
    with socket.create_connection(("127.0.0.1", mixed), timeout=5) as sock:
        socks_handshake(sock)
        sock.sendall(b"\x05\x01\x00\x01" + socket.inet_aton("192.0.2.53") + b"\x00\x35")
        version, result, _, kind = read_exact(sock, 4)
        assert (version, result) == (5, 0)
        read_exact(sock, {1: 4, 4: 16}[kind] + 2)
        query = dns.message.make_query(name, "A")
        sock.sendall(query.to_wire(prepend_length=True))
        reply = dns.message.from_wire(read_exact(sock, int.from_bytes(read_exact(sock, 2), "big")))
        assert query.is_response(reply)
        return dns_test.marker(reply)


def remote_ip_rules(executable, root):
    """Native rule updates change egress in place and survive offline restart."""
    root.mkdir()
    published = root / "published"
    published.mkdir()
    initial = root / "initial.srs"
    def compile_to(path, cidr):
        source = root / "rules.json"
        source.write_text(json.dumps({"version": 3, "rules": [{"ip_cidr": cidr}]}))
        subprocess.run([executable, "rule-set", "compile", str(source), "-o", str(path)], check=True)
    compile_to(initial, "127.0.0.1/32")
    (published / "ips.srs").write_bytes(initial.read_bytes())
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=published))
    download_port = server.server_address[1]
    with http_server() as origin, socks_server([download_port], origin) as (proxy, calls), \
            (root / "sing-box.log").open("w") as log, PortReservations() as ports:
        mixed = ports.reserve()
        policy = {"connectionFragments": {"10-ips.json": {
            "rules": [{"rule_set": "remote-ips", "outbound": "direct"}],
            "rule_set": [{"type": "remote", "tag": "remote-ips", "format": "binary",
                          "url": f"http://127.0.0.1:{download_port}/ips.srs", "initial_path": str(initial),
                          "update_interval": "1s", "http_client": {"detour": "proxy"}}]}}}
        config = {"inbounds": [{"type": "socks", "listen": "127.0.0.1", "listen_port": mixed}],
                  "outbounds": [{"type": "direct", "tag": "direct"},
                                {"type": "socks", "tag": "proxy", "server": "127.0.0.1", "server_port": proxy}],
                  "route": assembler.domain_policy.compile_policy(policy)["connection_route"],
                  "experimental": {"cache_file": {"enabled": True, "path": str(root / "cache.db")}}}
        (root / "network.json").write_text(json.dumps(config))
        ports.close()
        with serve(server), proxy_process(executable, root, log, mixed):
            assert socks_http(mixed, "127.0.0.1", origin) == "direct"
            updated = root / "updated.srs"
            compile_to(updated, "192.0.2.0/24")
            offset = (root / "sing-box.log").stat().st_size
            updated.replace(published / "ips.srs")
            deadline = time.monotonic() + 15
            while socks_http(mixed, "127.0.0.1", origin) != "proxy":
                assert time.monotonic() < deadline, (root / "sing-box.log").read_text()
                time.sleep(0.1)
            assert ("127.0.0.1", download_port) in calls
            # A completed refresh confirms the cache write before offline restart.
            while b"updated rule-set remote-ips" not in (root / "sing-box.log").read_bytes()[offset:]:
                assert time.monotonic() < deadline, (root / "sing-box.log").read_text()
                time.sleep(0.1)
        with proxy_process(executable, root, log, mixed):
            assert socks_http(mixed, "127.0.0.1", origin) == "proxy"


def purpose_paths(args, templates):
    """Run the catalog through DNS and real proxy paths, including saved selections."""
    with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
        root = Path(temp)
        key, cert = certificate(root)
        # Observe the egress of each encrypted query even on a reused connection.
        peers = {}

        def received(wire, peer):
            name = dns.message.from_wire(wire).question[0].name.to_text().rstrip(".").lower()
            peers.setdefault(name, set()).add(peer)

        upstreams, ports = [], []
        for branch, protocol in enumerate(("tls", "https")):
            resolver = Resolver("global", branch)
            # Ordinary domains share a CN address, including the hideme fallback.
            resolver.ipv4 = "223.5.5.5"
            resolver.ipv4_by_name = {"foreign-transport.example.org": "1.1.1.1", "dns.alidns.com": "1.1.1.1"}
            port = stack.enter_context(encrypted_server(resolver, protocol, key, cert, on_query=received))
            ports.append(port)
            upstreams.append({"protocol": protocol, "address": "127.0.0.1", "port": port, "serverName": "resolver.test"})
        origin = stack.enter_context(http_server())
        sources = {name: f"127.0.0.{i}" for i, name in enumerate(
            ("cn", "east", "west", "media", "push", "apple", "google"), start=1)}
        exits = {name: stack.enter_context(socks_server(ports, [origin, 22, 222, 2222, 3389, 853],
                                                       source_address=(source, 0)))
                 for name, source in sources.items()}
        relay, relay_calls = stack.enter_context(socks_server([port for port, _ in exits.values()], []))
        provider = {
            "outbounds": [{"type": "socks", "tag": "path-" + name, "server": "127.0.0.1", "server_port": port}
                          for name, (port, _) in exits.items() if name != "cn"],
            "exits": {name: {"paths": ["path-" + name]} for name in exits if name != "cn"},
            "groups": {name: {"exits": [n for n in exits if n != "cn"], "default": default}
                       for name, default in (("proxy", "east"), ("hideme", "west"),
                                             ("cryptocurrency", "west"), ("streaming", "media"), ("apns", "push"),
                                             ("apple", "apple"), ("google", "google"))} |
                      {"downloads": "proxy", "payment": "hideme", "giffgaff": "cryptocurrency"},
        }
        policy = json.loads(Path(args.purpose_policy).read_text())
        policy.update(groups={name: {"upstreams": upstreams} for name in ["cn", "global", *policy["purposeGroups"]]},
                      tunnelGroups=["global", *policy["purposeGroups"]], caStore=str(cert),
                      tunnelPortBase=17600)
        # No test process can reach the public addresses from the catalog or DNS answers.
        base = copy.deepcopy(templates["combined"])
        base["outbounds"] = [node if node["tag"] != "direct" else {
            "type": "socks", "tag": "direct", "server": "127.0.0.1", "server_port": exits["cn"][0]}
            for node in base["outbounds"]]
        dns_ports, proxy_ports, front, mixed = reserve_listeners(stack, policy, base, ipv4_only=True)
        api_port = proxy_ports.reserve()
        base["experimental"]["clash_api"] = {"external_controller": f"127.0.0.1:{api_port}"}
        secret = root / "clash-secret"
        secret.write_text("synthetic-clash-token")
        for name, value in (("base", base), ("policy", policy), ("provider", provider)):
            (root / f"{name}.json").write_text(json.dumps(value))
        selection = root / "selections.json"
        for chosen in ("west", "east"):
            if chosen == "east":
                for node in provider["outbounds"]:
                    node["detour"] = "CHAIN"
                (root / "provider.json").write_text(json.dumps(provider))
                (root / "chain.json").write_text(json.dumps({"outbounds": [
                    {"type": "socks", "tag": "front", "server": "127.0.0.1", "server_port": relay},
                    {"type": "selector", "tag": "CHAIN", "outbounds": ["front"]},
                ]}))
            peers.clear()
            selection.write_text(json.dumps({"giffgaff": chosen}))
            generation = root / chosen
            generation.mkdir()
            dns_test.runtime.prepare(SimpleNamespace(
                policy=root / "policy.json", base=root / "base.json", provider=root / "provider.json",
                selections=selection, fragments=None, connections=None,
                dnsdist=args.dnsdist, sing_box=args.sing_box, ipv4_only=True,
                fakeip_exclude=None, wireguard_key=None, wireguard_peer=None), generation)
            renderer.render(generation / "network.json", generation / "provider.json", generation / "network.json",
                            args.sing_box, clash_secret=secret)
            dns_test.runtime.publish(root, generation)
            aliases = json.loads((generation / "dns-groups.json").read_text())
            assert aliases["giffgaff"] == aliases["cryptocurrency"]
            assert aliases["payment"] == aliases["hideme"]
            proxy_ports.close()
            with (generation / "sing-box.log").open("w") as log, \
                    proxy_process(args.sing_box, generation, log, mixed), \
                    dns_test.running(args.dnsdist, generation, [front, policy["bootstrapPort"], policy["clientPort"]], dns_ports):
                services = {"site_dns": "active", "sing_box": "active", "tailscale": "disabled", "mullvad": "connected"}
                with mock.patch.object(public, "service_states", return_value=services):
                    assert public.refresh(root, clash_port=api_port)
                snapshot = json.loads((root / "public-status.json").read_text())
                bound = snapshot["purposes"]["giffgaff"]
                assert bound["target"] == "cryptocurrency" and bound["pinned"] == chosen, bound
                assert {"west", "east"} <= set(bound["exits"]) and bound["active"] == "path-" + chosen, bound
                assert "synthetic-clash-token" not in json.dumps(snapshot)
                with contextlib.redirect_stdout(io.StringIO()) as report:
                    assert trace.trace(trace.parse_target(f"http://binance.com:{origin}"), True, {
                        "clash_port": api_port, "curl": "curl"
                    }, root) == 0
                for marker in ("cryptocurrency", "path-" + chosen, "223.5.5.5", "SOCKS5h",
                               f"real :{front}", f"client :{policy['clientPort']}", "TTL=", "ms"):
                    assert marker in report.getvalue(), report.getvalue()
                cases = [
                    ("github.com", "west"), ("release-assets.githubusercontent.com", "east"),
                    ("storage.googleapis.com", "east"), ("discord-attachments.storage.googleapis.com", "east"),
                    ("youtube.com", "media"), ("google.com", "google"), ("tv.apple.com", "media"),
                    ("push.apple.com", "push"), ("apple.com", "apple"), ("binance.com", chosen),
                    ("paypal.com", "west"), ("alipay.hk", "east"), ("biliintl.com", "east"),
                    ("wetv.qq.com", "east"),
                    ("baidu.com", "cn"), ("qq.com", "cn"), ("weixin.qq.com", "cn"),
                    ("foo.weixin.qq.com", "cn"), ("jd.com", "cn"), ("taobao.com", "cn"),
                    ("tencent.com", "cn"), ("mmbiz.qpic.cn", "cn"), ("imap.wo.cn", "cn"),
                    ("aliapp.org", "cn"), ("snssdk.com", "cn"), ("fixture.snssdk.com", "cn"),
                    ("getui.com", "cn"), ("getui.net", "cn"), ("jpush.io", "cn"),
                    ("cdn.jsdelivr.net", "cn"),
                    # The general overseas seed also contains this domestic domain.
                    ("hsbc.com.cn", "cn"),
                    ("unclassified-fixture.example.cn", "cn"),
                    ("unclassified-fixture.example.org", "west"),
                ]
                for domain, expected in cases:
                    for _, calls in exits.values():
                        calls.clear()
                    assert dns_test.marker(dns_test.query(front, domain)) == "223.5.5.5"
                    assert socks_http(mixed, domain, origin) == "proxy", domain
                    assert (domain, origin) in exits[expected][1], (domain, expected, exits)
                    assert all((domain, origin) not in calls for name, (_, calls) in exits.items() if name != expected)
                if chosen == "east":
                    assert ("127.0.0.1", exits[chosen][0]) in relay_calls, relay_calls
                for _, calls in exits.values():
                    calls.clear()
                assert socks_http(mixed, "223.5.5.5", origin) == "proxy"
                assert ("223.5.5.5", origin) in exits["cn"][1]
                # The same service follows its real destination's geography, even
                # when a domain's ordinary purpose would select a different exit.
                geography = [
                    (host, port, address, expected, None)
                    for host, address, expected in (
                        ("223.5.5.5", "223.5.5.5", "cn"), ("1.1.1.1", "1.1.1.1", "west"),
                        ("cn-transport.example.org", "223.5.5.5", "cn"),
                        ("foreign-transport.example.org", "1.1.1.1", "west"))
                    for port in (22, 222, 2222, 3389, 853)
                ] + [
                    ("dns.google", origin, "223.5.5.5", "cn", None),
                    ("dns.alidns.com", origin, "1.1.1.1", "west", None),
                    ("cn-transport.example.org", origin, "223.5.5.5", "cn", b"SSH-2.0-fixture\r\n"),
                    ("foreign-transport.example.org", origin, "1.1.1.1", "west", b"SSH-2.0-fixture\r\n"),
                ]
                for host, port, address, expected, payload in geography:
                    for _, calls in exits.values():
                        calls.clear()
                    assert socks_http(mixed, host, port, payload) == "proxy", (host, port)
                    assert (address, port) in exits[expected][1], (host, port, expected, exits)
                assert dns_test.query(front, "musicps.p2p.qq.com").rcode() == 3
                for _, calls in exits.values():
                    calls.clear()
                try:
                    socks_http(mixed, "musicps.p2p.qq.com", origin)
                except (OSError, EOFError) as error:
                    # A rejection after sniffing closes the accepted SOCKS stream.
                    assert str(error) in {"SOCKS connection rejected", "connection closed without an HTTP response"}, error
                    assert not any(port == origin for _, calls in exits.values() for _, port in calls)
                else:
                    raise AssertionError("PCDN request reached an exit")

            for domain, expected in cases:
                assert peers.get(domain) == {sources[expected]}, (domain, expected, peers.get(domain))

        # Concrete-node providers use the same catalog with all purposes following proxy.
        classic = {"outbounds": [{"type": "socks", "tag": "first", "server": "127.0.0.1", "server_port": exits["west"][0]}]}
        network = assembler.assemble(base, policy, ipv4_only=True)
        result = renderer.address_family(renderer.combine(network, classic))
        (root / "classic.json").write_text(json.dumps(result))
        subprocess.run([args.sing_box, "check", "-c", str(root / "classic.json")], check=True)

def main():
    parser = argparse.ArgumentParser()
    for arg in ("sing-box", "template", "purpose-policy", "dnsdist"):
        parser.add_argument("--" + arg, required=True)
    args = parser.parse_args()
    purpose_paths(args, json.loads(Path(args.template).read_text()))
    with tempfile.TemporaryDirectory(prefix="network-contract-") as directory, contextlib.ExitStack() as stack:
        root = Path(directory)
        key, cert = certificate(root)
        groups, resolvers, global_ports = {}, {}, []
        for group in ("cn", "global"):
            groups[group], resolvers[group] = {"upstreams": []}, []
            for branch, protocol in enumerate(("tls", "https")):
                resolver = Resolver(group, branch)
                resolver.ipv4, resolver.ipv6 = "127.0.0.1", "::1"
                resolvers[group].append(resolver)
                port = stack.enter_context(encrypted_server(resolver, protocol, key, cert))
                groups[group]["upstreams"].append({"protocol": protocol, "address": "127.0.0.1", "port": port, "serverName": "resolver.test"})
                if group == "global":
                    global_ports.append(port)
        direct_calls = []
        class Origin(BaseHTTPRequestHandler):
            def do_GET(self):
                direct_calls.append(self.headers["Host"])
                self.send_response_only(200)
                self.send_header("Content-Length", "6")
                self.end_headers()
                self.wfile.write(b"direct")
        origin = stack.enter_context(serve_pair(Origin, lambda port: TCPServer6(("::1", port), Origin)))
        proxy_context = socks_server(global_ports, origin)
        proxy, proxy_calls = proxy_context.__enter__()
        stack.callback(proxy_context.__exit__, None, None, None)
        policy = {"groups": groups, "tunnelGroups": ["global"], "caStore": str(cert),
                  "tunnelPortBase": 16600,
                  "routeFragments": {
                    "00-defaults.json": {"final": "proxy"},
                    "20-private.json": {"rules": [{"domain_suffix": ["home.arpa", "ts.net"], "outbound": "private"}]},
                    "40-route.json": {"rules": [
                      {"domain_regex": r"^UPPER\.test$", "outbound": "direct"},
                      {"domain_regex": r"(?i)^mixed\.test$", "outbound": "direct"},
                      {"domain": "special.example.test", "outbound": "proxy"},
                      {"domain": "api.other.test", "outbound": "direct"},
                      {"domain_regex": r"foo-\d+\.test", "outbound": "direct"},
                      {"type": "logical", "mode": "and", "rules": [
                        {"rule_set": "local-domains"}, {"domain_keyword": "excluded", "invert": True}
                      ], "outbound": "direct"},
                      {"domain_suffix": ["direct.test", "example.test"], "outbound": "direct"},
                      {"domain_suffix": "blocked.test", "action": "reject"},
                    ], "rule_set": [{"type": "inline", "tag": "local-domains", "rules": [
                        {"domain_suffix": ".ruleset.test"},
                        {"type": "logical", "mode": "or", "rules": [{"domain": "logical.test"}, {"domain_regex": "unanchored"}]}
                    ]}]}
                  }}
        connections = root / "connection.d"
        connections.mkdir()
        addresses = root / "addresses.jsonc"
        addresses.write_text('// local IP ranges\n{"version":3,"rules":[{"ip_cidr":["127.0.0.1/32"]},],}')
        # This earlier connection rule changes TCP routing while DNS keeps its
        # shared direct.test classification. Input files retain comments.
        (connections / "30-connection.jsonc").write_text(
            '{ // local transport policy\n "rules": ['
            '{"domain":"connection.direct.test", "port":' + str(origin) + ', "network":"tcp", "outbound":"fixture"},'
            '{"rule_set":"local-ips", "port":' + str(origin) + ', "outbound":"fixture"},],'
            '"rule_set":[{"type":"local","tag":"local-ips","path":' + json.dumps(str(addresses)) + '},], }')
        templates = json.loads(Path(args.template).read_text())
        base = templates["combined"]
        dns_ports, proxy_ports, front, mixed = reserve_listeners(stack, policy, base)
        model = assembler.domain_policy.compile_policy(policy, connection_directory=connections)
        _, transports = compiler.compile_policy(policy, root / "dns", model)
        config = assembler.assemble(base, policy, transports, model)
        api_port = proxy_ports.reserve()
        config["experimental"]["clash_api"] = {"external_controller": f"127.0.0.1:{api_port}", "secret": "synthetic-api-token"}
        def api(method="GET", data=None):
            request = urllib.request.Request(f"http://127.0.0.1:{api_port}/proxies/proxy", method=method,
                headers={"Authorization": "Bearer synthetic-api-token", "Content-Type": "application/json"},
                data=json.dumps(data).encode() if data is not None else None)
            with urllib.request.urlopen(request, timeout=5) as response:
                body = response.read()
                return json.loads(body) if body else None
        template = root / "template.json"
        provider = root / "provider.json"
        output = root / "network.json"
        template.write_text(json.dumps(config))
        node = {"type": "socks", "tag": "fixture", "server": "proxy-node.example", "server_port": proxy,
                "domain_resolver": {"server": "dns-bootstrap", "strategy": "ipv4_only"}}
        provider.write_text("// proxy credentials\n" + json.dumps({"outbounds": [node]}))
        renderer.render(template, provider, output, args.sing_box)
        validated = output.read_bytes()
        # Exercise the real validator and atomic publication before starting
        # the resolver/proxy stack with the last accepted configuration.
        provider.write_text(json.dumps({"outbounds": [node | {"server_port": "invalid-port"}]}))
        try:
            renderer.render(template, provider, output, args.sing_box)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid provider was published")
        assert output.read_bytes() == validated, "failed validation replaced the active configuration"
        provider.write_text("// proxy credentials\n" + json.dumps({"outbounds": [node]}))
        renderer.render(template, provider, output, args.sing_box)
        log = stack.enter_context((root / "sing-box.log").open("w"))
        with dns_test.processes(args, policy | dns_test.control(root, dns_ports), root / "dns", reservations=dns_ports):
            proxy_ports.close()
            with proxy_process(args.sing_box, root, log, mixed):
                assert "fixture" in api()["all"]
                api("PUT", {"name": "fixture"})
            with proxy_process(args.sing_box, root, log, mixed):
                wait_for_tunnels(front)
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    try:
                        if api()["now"] == "fixture":
                            break
                    except OSError:
                        pass
                    time.sleep(0.05)
                else:
                    raise AssertionError("proxy selection did not survive restart")
                for domain, expected in (("a.direct.test", "direct"), ("a.proxy.test", "proxy"),
                                         ("api.other.test", "direct"), ("apixother.test", "proxy"),
                                         ("special.example.test", "proxy"), ("other.example.test", "direct"),
                                         ("foo-123.test", "direct"), ("foo-abc.test", "proxy"),
                                         ("a.ruleset.test", "direct"), ("ruleset.test", "proxy"),
                                         ("excluded.ruleset.test", "proxy"), ("logical.test", "direct"),
                                         ("www.unanchored.example", "direct"), ("UPPER.test", "proxy"),
                                         ("MiXeD.test", "direct"), ("FOO-456.test", "direct")):

                    dns_test.query(front, domain)
                    expected_group = "cn" if expected == "direct" else "global"
                    assert any(call["name"] == domain.lower() + "." for r in resolvers[expected_group] for call in r.calls), domain
                    assert socks_http(mixed, domain, origin) == expected, domain
                dns_test.query(front, "connection.direct.test")
                assert any(c["name"] == "connection.direct.test." for resolver in resolvers["cn"] for c in resolver.calls)
                assert socks_http(mixed, "connection.direct.test", origin) == "proxy"
                assert socks_http(mixed, "127.0.0.1", origin) == "proxy"
                forwarded = [call for call in proxy_calls if call[1] == origin]
                assert "a.direct.test" in direct_calls and forwarded
                direct_calls.clear()
                for domain in ("blocked.test", "x.blocked.test"):
                    try:
                        socks_http(mixed, domain, origin)
                    except EOFError as error:
                        assert str(error) == "connection closed without an HTTP response", error
                    else:
                        raise AssertionError("blocked connection reached an origin")
                assert dns_test.marker(dns_test.query(front, "route.proxy.test")) == "127.0.0.1"
                assert dns_test.marker(dns_test.query(front, "sf.retry.proxy.test")) == "127.0.0.1"
                deadline = time.monotonic() + 8
                while not all(("127.0.0.1", port) in proxy_calls for port in global_ports):
                    assert time.monotonic() < deadline, "both TLS legs must cross proxy"
                    time.sleep(0.05)
                assert all(("127.0.0.1", port) in proxy_calls for port in global_ports), "both TLS legs must cross proxy"
                cn_ports = {u["port"] for u in groups["cn"]["upstreams"]}
                assert not any(port in cn_ports for _, port in proxy_calls), "CN transport must stay direct"
                assert any(c["name"] == "proxy-node.example." for r in resolvers["cn"] for c in r.calls), "proxy endpoint requires explicit CN bootstrap"
                assert not any(c["name"] == "proxy-node.example." for r in resolvers["global"] for c in r.calls), "proxy endpoint bootstrap recursed through GLOBAL"
                proxy_context.__exit__(None, None, None)
                # The registered cleanup is idempotent for this fixture.
                assert dns_test.query(front, "allfail-after-stop.proxy.test").rcode() == 2
                assert dns_test.marker(dns_test.query(front, "still-online.direct.test")) == "127.0.0.1"
            # Verify both the live transport error above and the no-server state
            # after the lazy probes have observed the stopped listeners.
            deadline = time.monotonic() + 12
            while True:
                servers, _ = dns_test.status(args, root / "dns")
                if all(servers["global", order][3] == "DOWN" for order in (1, 2)):
                    break
                assert time.monotonic() < deadline, servers
                time.sleep(0.2)
            assert dns_test.query(front, "allfail-without-process.proxy.test").rcode() == 2
            assert dns_test.marker(dns_test.query(front, "direct-without-process.direct.test")) == "127.0.0.1"
            assert not direct_calls, direct_calls
            assert [call for call in proxy_calls if call[1] == origin] == forwarded

        # SOCKS forwards ordinary domain names intact in either address family mode.
        family_policy = policy | {"routeFragments": policy["routeFragments"] | {
            "30-family.json": {"rules": [{"domain_suffix": "proxy.test", "outbound": "proxy"}]}
        }}
        family_model = assembler.domain_policy.compile_policy(family_policy | {
            "connectionFragments": base["_connectionFragments"]})
        with socks_server(global_ports, origin) as (family_proxy, calls):
            dns_ports, proxy_ports, front, mixed = reserve_listeners(stack, family_policy, base)
            provider.write_text(json.dumps({"outbounds": [node | {"server_port": family_proxy}]}))
            for only4 in (True, False):
                directory = root / ("ipv4" if only4 else "restored")
                _, transports = compiler.compile_policy(family_policy, directory, family_model, only4)
                template.write_text(json.dumps(assembler.assemble(base, family_policy,
                    transports, family_model, only4)))
                renderer.render(template, provider, output, args.sing_box)
                proxy_ports.close()
                with dns_test.processes(args, family_policy, directory, ipv4_only=only4, reservations=dns_ports), \
                     proxy_process(args.sing_box, root, log, mixed):
                    wait_for_tunnels(front)
                    answer = dns_test.query(front, "family.proxy.test", "AAAA")
                    assert answer.rcode() == 0 and bool(answer.answer) != only4
                    assert socks_http(mixed, "family.direct.test", origin) == "direct"
                    calls.clear()
                    assert socks_http(mixed, "family.proxy.test", origin) == "proxy"
                    assert ("family.proxy.test", origin) in calls, calls
                    if only4:
                        try:
                            socks_http(mixed, "::1", origin)
                        except OSError as error:
                            assert str(error) == "SOCKS connection rejected", error
                            assert ("::1", origin) not in calls
                        else:
                            raise AssertionError("IPv6 destination reached the remote proxy in IPv4 mode")
                    else:
                        assert socks_http(mixed, "::1", origin) == "direct"

        # Two domains resolve to the same origin but retain different egress
        # when clients send only an address, including after a process restart.
        fake_policy = policy | {"tunnelGroups": ["cn", "global"], "connectionFragments": {
            "30-fakeip.json": {"rules": [
                {"domain": "foo.direct.test", "outbound": "first"},
                {"domain": "bar.direct.test", "outbound": "second"},
                {"domain": "ip.direct.test", "action": "resolve", "server": "dns-policy"},
                {"domain": "ip.direct.test", "ip_cidr": "127.0.0.1/32", "outbound": "second"},
            ]}}}
        fake_base = templates["fakeip"]
        fake_model = assembler.domain_policy.compile_policy(fake_policy | {
            "connectionFragments": fake_base["_connectionFragments"] | fake_policy["connectionFragments"]})
        exclude = root / "fakeip-exclude.jsonc"
        exclude.write_text('// Applications that need real addresses\n{"domain":["real.direct.test"],"domain_suffix":["exclude.direct.test"]}')
        saved = {}
        with socks_server(global_ports, origin) as (first, first_calls), socks_server([], origin) as (second, second_calls):
            dns_ports, proxy_ports, front, mixed = reserve_listeners(stack, fake_policy, fake_base)
            fake_dns = fake_policy["clientPort"]
            provider.write_text(json.dumps({"outbounds": [node | {"tag": tag, "server_port": port}
                for tag, port in (("first", first), ("second", second))]}))
            for only4 in (False, True, False):
                directory = root / "fakeip-dns"
                _, transports = compiler.compile_policy(fake_policy, directory, fake_model, only4)
                template.write_text(json.dumps(assembler.assemble(fake_base, fake_policy,
                    transports, fake_model, only4)))
                renderer.render(template, provider, output, args.sing_box)
                proxy_ports.close()
                with dns_test.processes(args, fake_policy, directory, ipv4_only=only4, reservations=dns_ports,
                                        fakeip_exclude=exclude), proxy_process(args.sing_box, root, log, mixed):
                    wait_for_tunnels(front)
                    for name, calls in (("foo.direct.test", first_calls), ("bar.direct.test", second_calls),
                                        ("ip.direct.test", second_calls)):
                        reply = dns_test.query(fake_dns, name)
                        assert 1 <= reply.answer[0].ttl <= 5
                        address = dns_test.marker(reply)
                        assert ipaddress.ip_address(address) in ipaddress.ip_network("198.18.0.0/15"), address
                        assert address == saved.setdefault(name, address), "FakeIP changed across restart"
                        first_calls.clear()
                        second_calls.clear()
                        assert socks_http(mixed, address, origin, payload=b"opaque payload") == "proxy"
                        destination = "127.0.0.1" if name == "ip.direct.test" else name
                        assert (destination, origin) in calls, (name, first_calls, second_calls)
                        assert sum(port == origin for _, port in first_calls + second_calls) == 1
                    assert saved["foo.direct.test"] != saved["bar.direct.test"]
                    assert hijacked_query(mixed, "foo.direct.test") == saved["foo.direct.test"]
                    assert hijacked_query(mixed, "real.direct.test") == "127.0.0.1"
                    first_calls.clear()
                    assert socks_http(mixed, saved["foo.direct.test"], origin,
                        payload=b"GET / HTTP/1.0\r\nHost: bar.direct.test\r\n\r\n") == "proxy"
                    assert ("foo.direct.test", origin) in first_calls, "sniff replaced the restored domain"
                    assert not any(c["name"] == "foo.direct.test." for r in resolvers["cn"] for c in r.calls)
                    answer = dns_test.query(fake_dns, "foo.direct.test", "AAAA")
                    assert answer.rcode() == 0 and bool(answer.answer) != only4
                    if not only4:
                        address6 = dns_test.marker(answer)
                        assert ipaddress.ip_address(address6) in ipaddress.ip_network("2001:2::/48")
                        assert address6 == saved.setdefault("ipv6", address6)
                        assert socks_http(mixed, address6, origin, payload=b"opaque payload") == "proxy"
                    for kind in ("HTTPS", "SVCB"):
                        answer = dns_test.query(fake_dns, "foo.direct.test", kind)
                        assert answer.rcode() == 0 and not answer.answer
                        answer = dns_test.query(fake_dns, "real.direct.test", kind)
                        assert answer.rcode() == 0 and not answer.answer
                    for kind in ("TXT", "MX"):
                        answer = dns_test.query(fake_dns, "records.direct.test", kind)
                        assert answer.rcode() == 0 and answer.answer
                    assert dns_test.marker(dns_test.query(fake_dns, "real.direct.test")) == "127.0.0.1"
                    assert dns_test.marker(dns_test.query(fake_dns, "app.exclude.direct.test")) == "127.0.0.1"
                    assert dns_test.marker(dns_test.query(front, "bar.direct.test")) == "127.0.0.1"
                    assert dns_test.marker(dns_test.query(fake_dns, "controlplane.tailscale.com")) == "127.0.0.1"
                    assert dns_test.query(fake_dns, "private.home.arpa").rcode() == 3
                    assert dns_test.query(fake_dns, "blocked.test").rcode() == 3

        remote_ip_rules(args.sing_box, root / "remote-rules")
        print(json.dumps({"success": True, "scope": "DNS + proxy egress, remote rule updates and offline cache"}))


if __name__ == "__main__":
    main()
    checks.complete("routing")
