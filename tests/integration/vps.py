"""Exercise generated credentials, native proxy protocols and client artifacts."""
import argparse
import base64
import configparser
import contextlib
import copy
from functools import partial
import hashlib
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

import yaml
import dns.message
import dns.query

from tests.support import ROOT, load_script
from tests.fixtures.dns_fixture import Resolver, certificate, encrypted_server
from tests.fixtures.network_fixture import PortReservations, TCP, UDP, http_server, socks_server, socks_http, proxy_process, serve

model = load_script("vps/model.py")
clients = load_script("vps/clients.py")
gc_state = load_script("vps/gc_state.py")
cert_script = load_script("vps/certificate.py")
SERVER_SING_BOX = "sing-box"
CLIENT_SING_BOX = "sing-box"


class InventoryProtocol(unittest.TestCase):
    def inventory(self):
        return yaml.safe_load((ROOT / "data/secrets/vps.example.yaml").read_text())

    def test_node_declaration_validation_and_architectures(self):
        base = self.inventory()
        default_meta = model.Inventory(base).metadata()["nodes"]
        self.assertNotIn("system", default_meta["edge"])

        unsupported = copy.deepcopy(base)
        unsupported["nodes"]["west"]["system"] = "aarch64-linux"
        with self.assertRaises(model.DeclarationError):
            model.Inventory(unsupported)

        static_origin = copy.deepcopy(base)
        static_origin["nodes"]["west"]["system"] = "x86_64-linux"
        static_origin["nodes"]["edge"].update(dhcp=False, addresses=["192.0.2.10/24"])
        static_origin["nodes"]["edge"]["modules"] = ["modules/vps/http-origin.nix"]
        static_origin["secrets"]["edge-http-origin-prefix"] = "/origin-segment_1"
        origin_inv = model.Inventory(static_origin)
        origin_meta = origin_inv.metadata()["nodes"]
        self.assertNotIn("system", origin_meta["west"])

        rotated = copy.deepcopy(static_origin)
        rotated["secrets"]["edge-http-origin-prefix"] = "/origin-segment_2"
        rotated_inv = model.Inventory(rotated)
        self.assertNotEqual(origin_meta["edge"]["release"], rotated_inv.metadata()["nodes"]["edge"]["release"])

        with tempfile.TemporaryDirectory() as temp:
            prep_root = Path(temp)
            subprocess.run(
                [sys.executable, str(ROOT / "scripts/vps/prepare.py")],
                input=yaml.safe_dump(static_origin),
                text=True,
                cwd=prep_root,
                check=True,
                capture_output=True,
            )
            certificate_secrets = prep_root / "tmp/vps/secrets/certificates.json"
            self.assertTrue(certificate_secrets.is_file())
            self.assertEqual(stat.S_IMODE(certificate_secrets.stat().st_mode), 0o600)
            self.assertEqual(
                {p.name for p in (prep_root / "tmp/vps/workers/certificates").iterdir()},
                {"index.js", "auth.js", "wrangler.json", ".wrangler"},
            )
            prefix_file = prep_root / "tmp/vps/nodes/edge" / origin_meta["edge"]["release"] / "http-origin-prefix"
            self.assertEqual(prefix_file.read_text().strip(), "/origin-segment_1")
            self.assertEqual(prefix_file.stat().st_mode & 0o777, 0o600)
            west_dir = prep_root / "tmp/vps/nodes/west" / origin_meta["west"]["release"]
            self.assertFalse((west_dir / "http-origin-prefix").exists())

        with tempfile.TemporaryDirectory() as temp:
            gc_root = Path(temp)
            store_v1 = gc_root / "store-v1"
            store_v2 = gc_root / "store-v2"
            for store_dir, rel, cert_id in ((store_v1, "rel-v1", "cert-a"), (store_v2, "rel-v2", "cert-b")):
                units = store_dir / "etc/systemd/system"
                units.mkdir(parents=True)
                (units / "site-vps-proxy.service").write_text(
                    f"LoadCredential=proxy.json:/var/lib/site-vps/releases/{rel}/proxy.json\n"
                    f"LoadCredential=tls.crt:/var/lib/site-vps-certificate/{cert_id}/current/tls.crt\n"
                )
            runtime = gc_root / "run"
            profiles = gc_root / "profiles"
            runtime.mkdir()
            profiles.mkdir()
            (runtime / "current-system").symlink_to(store_v2)
            (profiles / "system-1-link").symlink_to(store_v1)
            releases_dir = gc_root / "releases"
            certs_dir = gc_root / "certs"
            for name in ("rel-v1", "rel-v2", "rel-old", "rel-fresh"):
                target = releases_dir / name
                target.mkdir(parents=True)
                if name != "rel-fresh":
                    os.utime(target, (100, 100))
            for name in ("cert-a", "cert-b", "cert-old"):
                target = certs_dir / name
                target.mkdir(parents=True)
                os.utime(target, (100, 100))
            found_rel, found_cert = gc_state.referenced_ids(gc_state.system_roots(profiles, runtime))
            self.assertEqual(found_rel, {"rel-v1", "rel-v2"})
            self.assertEqual(found_cert, {"cert-a", "cert-b"})
            gc_state.prune_directory(releases_dir, found_rel, grace_seconds=900, now=2000)
            gc_state.prune_directory(certs_dir, found_cert, grace_seconds=900, now=2000)
            self.assertEqual({p.name for p in releases_dir.iterdir()}, {"rel-v1", "rel-v2", "rel-fresh"})
            self.assertEqual({p.name for p in certs_dir.iterdir()}, {"cert-a", "cert-b"})
            cert_dir = certs_dir / "cert-a"
            generations = {"current": "active-hash", "previous": "previous-hash", "pending": "pending-hash"}
            for name, target in generations.items():
                (cert_dir / target).mkdir()
                (cert_dir / name).symlink_to(target)
                (cert_dir / f".{name}-next").symlink_to(target)
            (cert_dir / "stale-hash").mkdir()
            (cert_dir / "changed").touch()
            (cert_dir / ".lock").touch()
            for entry in cert_dir.iterdir():
                os.utime(entry, (100, 100), follow_symlinks=False)
            (cert_dir / ".candidate-live").mkdir()
            os.utime(cert_dir / ".candidate-live", (1950, 1950))
            removed = gc_state.prune_certificate_bundles(cert_dir, grace_seconds=900, now=2000)
            self.assertEqual(removed, ["stale-hash"])
            self.assertEqual(
                {p.name for p in cert_dir.iterdir()},
                {
                    "active-hash", "previous-hash", "pending-hash", ".candidate-live", "changed", ".lock",
                    "current", "previous", "pending", ".current-next", ".previous-next", ".pending-next",
                },
            )
            for name, invalid in (("previous", ".."), ("pending", "nested/bundle")):
                with self.subTest(link=name):
                    link = cert_dir / name
                    link.unlink()
                    link.symlink_to(invalid)
                    self.assertEqual(gc_state.prune_certificate_bundles(cert_dir, grace_seconds=0), [])
                    self.assertTrue((cert_dir / ".candidate-live").is_dir())
                    link.unlink()
                    link.symlink_to(generations[name])
            with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
                with self.assertRaises(PermissionError):
                    gc_state.referenced_ids(gc_state.system_roots(profiles, runtime))
            bad_req = gc_root / "bad-cert-request.json"
            bad_req.write_text(json.dumps({"url": "http://example.com/edge", "token": "tok", "serverName": "edge.example.com"}))
            with self.assertRaisesRegex(ValueError, "https://"):
                cert_script.refresh(bad_req, gc_root / "cert-state", gc_root / "ca.pem")

        invalid_cases = [
            (lambda d: d["nodes"]["edge"].update(udpSlot=True), "nodes.edge.udpSlot"),
            (lambda d: d["nodes"]["edge"].update(swapMiB=False), "nodes.edge.swapMiB"),
            (lambda d: d["nodes"]["edge"]["sshServer"].update(port=True), "nodes.edge.sshServer.port"),
            (lambda d: d["nodes"]["edge"]["sshServer"].update(port=443), "nodes.edge.sshServer.port"),
            (lambda d: d["nodes"]["west"].update(web={"edge.example.com": "http://127.0.0.1:8080"}), "nodes.west.web"),
            (lambda d: d["exits"]["edge-native"].update(ipv6="false"), "exits.edge-native.ipv6"),
            (lambda d: d["exits"]["edge-native"].update(udp="false"), "exits.edge-native.udp"),
            (lambda d: d["workers"]["certificates"].update(url="http://example.com/cert"), "workers.certificates.url"),
            (lambda d: d["nodes"]["edge"].pop("uefi"), "nodes.edge.uefi"),
            (lambda d: d["nodes"]["edge"].update(uefi=1), "nodes.edge.uefi"),
            (lambda d: d["nodes"]["edge"].update(system="riscv64-linux"), "nodes.edge.system"),
            (lambda d: d["nodes"]["west"].update(address=d["nodes"]["edge"]["address"]), "nodes.west.address"),
            (lambda d: d["nodes"]["edge"].update(address="127.0.0.1"), "nodes.edge.address"),
            (lambda d: d["nodes"]["edge"].update(address="0.0.0.0"), "nodes.edge.address"),
            (lambda d: d["nodes"]["edge"].update(dhcp=False), "nodes.edge.addresses"),
            (lambda d: d["nodes"]["edge"].update(modules=["modules/vps/missing.nix"]), "nodes.edge.modules[0]"),
            (lambda d: d["nodes"]["edge"].update(modules=["modules/vps/http-origin.nix"]), "secrets.edge-http-origin-prefix"),
            (lambda d: (d["nodes"]["edge"].update(modules=["modules/vps/http-origin.nix"]),
                        d["secrets"].update({"edge-http-origin-prefix": "/nested/path"})), "secrets.edge-http-origin-prefix"),
        ]
        for mutate, location in invalid_cases:
            with self.subTest(location=location):
                candidate = copy.deepcopy(base)
                mutate(candidate)
                with self.assertRaises(model.DeclarationError) as raised:
                    model.Inventory(candidate)
                self.assertIn(location, str(raised.exception))

    def test_certificate_refresh_atomicity_and_bundle_repair(self):
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
            root = Path(temp)
            ca_key, ca_cert = root / "ca.key", root / "ca.pem"
            subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(ca_key), "-out", str(ca_cert), "-days", "365",
                    "-subj", "/CN=Fixture Root CA",
                    "-addext", "basicConstraints=critical,CA:TRUE",
                    "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            def issue_leaf(label, san, days):
                leaf_key = root / f"{label}.key"
                leaf_csr = root / f"{label}.csr"
                leaf_crt = root / f"{label}.crt"
                leaf_ext = root / f"{label}.ext"
                leaf_ext.write_text(f"subjectAltName={san}\nbasicConstraints=CA:FALSE\n")
                subprocess.run(
                    [
                        "openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", str(leaf_key), "-out", str(leaf_csr),
                        "-subj", f"/CN={label}",
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                subprocess.run(
                    [
                        "openssl", "x509", "-req", "-in", str(leaf_csr),
                        "-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial",
                        "-out", str(leaf_crt), "-days", str(days), "-extfile", str(leaf_ext),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                cert_text = leaf_crt.read_text()
                key_text = leaf_key.read_text()
                identity = hashlib.sha256(leaf_crt.read_bytes() + leaf_key.read_bytes()).hexdigest()
                return cert_text, key_text, identity, leaf_crt, leaf_key

            _, _, _, api_crt, api_key = issue_leaf("api", "IP:127.0.0.1", 30)
            long_cert, long_key, long_id, _, _ = issue_leaf("long", "DNS:edge.example.com", 30)
            short_cert, short_key, short_id, _, _ = issue_leaf("short", "DNS:edge.example.com", 2)
            active_bundle = {"certificate": long_cert, "key": long_key}

            class CertHandler(BaseHTTPRequestHandler):
                def do_GET(self):
                    if self.headers.get("Authorization") != "Bearer fixture-token":
                        self.send_response(401)
                        self.end_headers()
                        return
                    body = json.dumps(active_bundle).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), CertHandler)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(api_crt, api_key)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            stack.enter_context(serve(server))

            state = root / "state"
            request_file = root / "request.json"
            request_file.write_text(json.dumps({
                "url": f"https://127.0.0.1:{server.server_port}/edge",
                "token": "fixture-token",
                "serverName": "edge.example.com",
            }))

            real_replace = os.replace
            marker_before_current = []
            interrupt_after_current = True

            def observed_replace(src, dst):
                if Path(dst) in (state / long_id, state / short_id):
                    self.assertEqual((state / "pending").readlink(), Path(dst).relative_to(state))
                if Path(dst) == state / "current":
                    changed_file = state / "changed"
                    marker_before_current.append(
                        changed_file.is_file() and stat.S_IMODE(changed_file.stat().st_mode) == 0o600
                    )
                real_replace(src, dst)
                if Path(dst) == state / "current" and interrupt_after_current:
                    raise RuntimeError("interrupted after current switch")

            with patch.object(cert_script.os, "replace", side_effect=observed_replace):
                with self.assertRaisesRegex(RuntimeError, "interrupted after current switch"):
                    cert_script.refresh(request_file, state, ca_cert)
            self.assertEqual(marker_before_current, [True])
            self.assertEqual((state / "current").readlink(), Path(long_id))
            self.assertEqual((state / "pending").readlink(), Path(long_id))
            self.assertTrue((state / "changed").is_file())
            self.assertFalse(cert_script.refresh(request_file, state, ca_cert))
            self.assertTrue((state / "changed").is_file())

            (state / "changed").unlink()
            (state / "pending").unlink()
            self.assertFalse(cert_script.refresh(request_file, state, ca_cert))
            self.assertFalse((state / "changed").exists())

            # An intact active bundle rejects a replacement within the 7-day window.
            active_bundle = {"certificate": short_cert, "key": short_key}
            with self.assertRaises(subprocess.CalledProcessError):
                cert_script.refresh(request_file, state, ca_cert)
            self.assertEqual((state / "current").readlink(), Path(long_id))

            # An incomplete active bundle drops the 7-day horizon so recovery succeeds.
            (state / long_id / "tls.key").unlink()
            self.assertTrue(cert_script.refresh(request_file, state, ca_cert))
            self.assertEqual((state / "current").readlink(), Path(short_id))
            self.assertEqual((state / "previous").readlink(), Path(long_id))
            self.assertFalse((state / "pending").is_symlink())
            self.assertTrue((state / "changed").is_file())

            # Missing or non-regular files under the active target rebuild in place.
            (state / "changed").unlink()
            (state / short_id / "tls.key").unlink()
            interrupt_after_current = False
            marker_before_current.clear()
            with patch.object(cert_script.os, "replace", side_effect=observed_replace):
                self.assertTrue(cert_script.refresh(request_file, state, ca_cert))
            self.assertEqual(marker_before_current, [True])
            self.assertEqual((state / short_id / "tls.key").read_text(), short_key)
            self.assertEqual((state / "previous").readlink(), Path(long_id))
            self.assertFalse((state / "pending").is_symlink())
            self.assertTrue((state / "changed").is_file())

            (state / "changed").unlink()
            decoy = root / "decoy.crt"
            decoy.write_text(short_cert)
            (state / short_id / "tls.crt").unlink()
            (state / short_id / "tls.crt").symlink_to(decoy)
            self.assertTrue(cert_script.refresh(request_file, state, ca_cert))
            self.assertFalse((state / short_id / "tls.crt").is_symlink())
            self.assertEqual((state / short_id / "tls.crt").read_text(), short_cert)
            self.assertEqual((state / "previous").readlink(), Path(long_id))
            self.assertTrue((state / "changed").is_file())

    def test_mobile_direct_dns_races_and_routing(self):
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
            root = Path(temp)
            key, cert = certificate(root)
            published = root / "published"
            published.mkdir()
            binary = published / "race.srs"
            source = root / "race.json"
            source.write_text(json.dumps({"version": 3, "rules": [{"domain_suffix": ["race.test"]}]}))
            subprocess.run([CLIENT_SING_BOX, "rule-set", "compile", str(source), "-o", str(binary)], check=True)
            rule_server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=published))
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            rule_server.socket = tls.wrap_socket(rule_server.socket, server_side=True)
            stack.enter_context(serve(rule_server))
            origin = stack.enter_context(http_server())
            resolvers, upstreams = [], []
            for branch, upstream in enumerate(clients.DNS_UPSTREAMS["direct"]):
                resolver = Resolver("cn", branch)
                resolver.ipv4 = f"127.0.0.{branch + 1}"
                port = stack.enter_context(encrypted_server(resolver, upstream["protocol"], key, cert, include_port=True))
                resolvers.append(resolver)
                upstreams.append(upstream | {"address": "127.0.0.1", "port": port, "serverName": "resolver.test"})
            proxy_dns = Resolver("global", 0)
            proxy_dns_port = stack.enter_context(encrypted_server(proxy_dns, "https", key, cert, include_port=True))
            socks, calls = stack.enter_context(socks_server(proxy_dns_port, origin))
            provider = {
                "outbounds": [{"type": "socks", "tag": "fixture-path", "server": "127.0.0.1", "server_port": socks}],
                "exits": {"fixture": {"paths": ["fixture-path"]}},
                "groups": {name: {"exits": ["fixture"], "default": "fixture"} for name in ("proxy", "hideme")},
            }
            catalog = {
                "rule_set_defaults": clients.purposes.CATALOG["rule_set_defaults"],
                "rule_sets": {"race": {"url": f"https://resolver.test:{rule_server.server_port}/race.srs"}},
                "final": "hideme",
                "rules": [
                    {"scope": "domain", "domain": "priority.race.test", "action": "route", "outbound": "proxy"},
                    {"scope": "domain", "domain": "blocked.race.test", "action": "reject"},
                    {"scope": "domain", "type": "logical", "mode": "or",
                     "rules": [{"rule_set": ["race"]}, {"domain": "direct.test"}],
                     "action": "route", "outbound": "direct"},
                ],
            }
            sing_box_policy = clients.purposes.sing_box
            with patch.dict(clients.DNS_UPSTREAMS, direct=upstreams), patch.object(
                    clients.purposes, "sing_box", side_effect=lambda groups: sing_box_policy(groups, catalog)):
                config = clients.mobile(provider)
            config["http_clients"][0]["tls"] = {"enabled": True, "certificate_path": str(cert)}
            ports = stack.enter_context(PortReservations())
            dns_port, socks_port = ports.reserve(TCP, UDP), ports.reserve()
            config["inbounds"] = [
                {"type": "direct", "tag": "dns-test", "listen": "127.0.0.1", "listen_port": dns_port},
                {"type": "socks", "tag": "socks-test", "listen": "127.0.0.1", "listen_port": socks_port},
            ]
            config["route"]["rules"].insert(0, {"inbound": "dns-test", "action": "hijack-dns"})
            for server in config["dns"]["servers"]:
                if server["type"] == "local":
                    continue
                if not server["tag"].startswith("dns-direct-"):
                    server.update(server="127.0.0.1", server_port=proxy_dns_port,
                                  tls={"enabled": True, "server_name": "resolver.test"})
                server["tls"]["certificate_path"] = str(cert)
            config["log"]["level"] = "debug"
            (root / "network.json").write_text(json.dumps(config))

            def query(name, kind="A"):
                return dns.query.tcp(dns.message.make_query(name, kind), "127.0.0.1", port=dns_port, timeout=10)

            def race(name, request, winner=0, cached=False):
                gates = [(threading.Event(), threading.Event()) for _ in resolvers]
                for resolver, gate in zip(resolvers, gates):
                    resolver.gates[name + "."] = gate
                with ThreadPoolExecutor(max_workers=1) as executor:
                    result = executor.submit(request)
                    try:
                        for arrived, _ in gates:
                            self.assertTrue(arrived.wait(8), f"all branches received {name}")
                        if winner is not None:
                            gates[winner][1].set()
                        response = result.result(timeout=8)
                        if cached:
                            # A repeat query succeeds even while every upstream response is held.
                            gates[winner][1].clear()
                            self.assertEqual(request().answer, response.answer)
                            self.assertEqual(sum(c["name"] == name + "." for c in resolvers[winner].calls), 1)
                        return response
                    finally:
                        for _, release in gates:
                            release.set()

            ports.close()
            with (root / "sing-box.log").open("w") as log, proxy_process(CLIENT_SING_BOX, root, log, socks_port):
                try:
                    bootstrap_resolvers = [i for i, resolver in enumerate(resolvers)
                                           if any(call["name"] == "resolver.test." for call in resolver.calls)]
                    self.assertEqual(bootstrap_resolvers, [0])
                    # Client traffic must use the rule set downloaded during startup.
                    binary.unlink()
                    for winner in range(len(resolvers)):
                        name = f"winner-{winner}.race.test"
                        reply = race(name, lambda name=name: query(name), winner, cached=True)
                        self.assertEqual(reply.answer[0][0].to_text(), resolvers[winner].ipv4)
                    self.assertEqual(race("nx.race.test", lambda: query("nx.race.test")).rcode(), 3)
                    nodata = race("nodata.race.test", lambda: query("nodata.race.test"))
                    self.assertEqual((nodata.rcode(), nodata.answer), (0, []))
                    for name in ("sf.race.test", "refused.race.test"):
                        self.assertEqual(query(name).rcode(), 0)
                    self.assertEqual(query("allfail.race.test").rcode(), 2)
                    self.assertEqual(race("timeout.race.test", lambda: query("timeout.race.test"), winner=None).rcode(), 2)
                    self.assertEqual(query("types.race.test", "TXT").answer[0][0].to_text(), '"cn"')
                    self.assertEqual(query("priority.race.test").answer[0][0].to_text(), proxy_dns.ipv4)
                    self.assertEqual(query("outside.test").answer[0][0].to_text(), proxy_dns.ipv4)
                    self.assertEqual(query("blocked.race.test").rcode(), 3)
                    self.assertEqual({c["name"] for c in proxy_dns.calls}, {"priority.race.test.", "outside.test."})
                    # Only the winning DoT response leads to a listening HTTP endpoint.
                    name = "connection.race.test"
                    resolvers[-1].ipv4_by_name[name] = "127.0.0.1"
                    resolvers[0].ipv4_by_name[name] = "127.0.0.2"
                    self.assertEqual(race(name, lambda: socks_http(socks_port, name, origin), len(resolvers) - 1), "direct")
                    self.assertEqual(socks_http(socks_port, "priority.race.test", origin), "proxy")
                    self.assertEqual(calls[-1], ("priority.race.test", origin))
                except BaseException:
                    print((root / "sing-box.log").read_text(), file=sys.stderr)
                    raise

    def test_exit_dns_races_and_cache(self):
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
            root = Path(temp)
            key, cert = certificate(root)
            origin = stack.enter_context(http_server())
            inventory = self.inventory()
            inventory["exits"] = {}
            observations = {}
            for name, group in (("first", "cn"), ("second", "global")):
                resolvers, ports = [], []
                for branch in range(2):
                    resolver = Resolver(group, branch)
                    # Branch zero returns SERVFAIL for sf.* and NXDOMAIN for nx.*.
                    port = stack.enter_context(encrypted_server(resolver, "https", key, cert, include_port=True))
                    resolvers.append(resolver)
                    ports.append(port)
                socks, calls = stack.enter_context(socks_server(ports, origin))
                inventory["exits"][name] = {
                    "nodes": ["edge"], "type": "socks",
                    "options": {"server": "127.0.0.1", "server_port": socks},
                    "dns": [{"type": "https", "server": "127.0.0.1", "server_port": port,
                             "path": "/dns-query", "tls": {"enabled": True, "server_name": "resolver.test",
                                                            "certificate_path": str(cert)}} for port in ports],
                }
                observations[name] = (resolvers, calls)
            inventory["subscriptions"] = {"primary": inventory["subscriptions"]["primary"] | {
                "entries": ["edge"], "exits": ["first", "second"],
                "groups": {"proxy": {"exits": ["first", "second"], "default": "first"}},
            }}
            vps = model.Inventory(inventory)
            server = vps.server("edge")
            with PortReservations() as reserved:
                ports = {"trojan": reserved.reserve(), "hysteria2": reserved.reserve(UDP)}
                for inbound in server["inbounds"]:
                    inbound.update(listen="127.0.0.1", listen_port=ports[inbound["type"]],
                                   tls={"enabled": True, "certificate_path": str(cert), "key_path": str(key)})
                (root / "network.json").write_text(json.dumps(server))
            with (root / "sing-box.log").open("w") as log, proxy_process(SERVER_SING_BOX, root, log, ports["trojan"], tls_cert=cert):
                for name, (resolvers, calls) in observations.items():
                    path = next(p for p in vps.provider("primary", "trojan")["outbounds"]
                                if p["tag"] == f"edge · [{name}] · Trojan")
                    path.update(server="127.0.0.1", server_port=ports["trojan"],
                                tls={"enabled": True, "server_name": "resolver.test", "certificate_path": str(cert)})
                    client = root / name
                    client.mkdir()
                    with PortReservations() as reserved:
                        port = reserved.reserve()
                        (client / "network.json").write_text(json.dumps({
                            "inbounds": [{"type": "socks", "listen": "127.0.0.1", "listen_port": port}], "outbounds": [path]}))
                    with (client / "sing-box.log").open("w") as client_log, proxy_process(CLIENT_SING_BOX, client, client_log, port):
                        for domain in ("cached.fixture.example", "sf.fixture.example"):
                            self.assertEqual(socks_http(port, domain, origin), "proxy", (root / "sing-box.log").read_text())
                            self.assertEqual(calls[-1], (resolvers[0].ipv4, origin))
                        counts = [len(resolver.calls) for resolver in resolvers]
                        release_cached = threading.Event()
                        for resolver in resolvers:
                            resolver.gates["cached.fixture.example."] = (threading.Event(), release_cached)
                        try:
                            self.assertEqual(socks_http(port, "cached.fixture.example", origin), "proxy")
                            self.assertTrue(
                                any(len(resolver.calls) == count for resolver, count in zip(resolvers, counts))
                            )
                        finally:
                            for resolver in resolvers:
                                resolver.gates.pop("cached.fixture.example.", None)
                            release_cached.set()
                        before = [call for call in calls if call[1] == origin]
                        for domain in ("nx.fixture.example", "allfail.fixture.example"):
                            release = threading.Event()
                            if domain.startswith("nx."):
                                resolvers[1].gates[domain + "."] = (threading.Event(), release)
                            try:
                                with self.subTest(exit=name, domain=domain):
                                    with self.assertRaisesRegex(EOFError, "connection closed without an HTTP response"):
                                        socks_http(port, domain, origin)
                                    for resolver in resolvers[:1] if domain.startswith("nx.") else resolvers:
                                        self.assertTrue(any(call["name"] == domain + "." for call in resolver.calls))
                            finally:
                                release.set()
                        self.assertEqual(socks_http(port, "recovery.fixture.example", origin), "proxy")
                        self.assertEqual([call for call in calls if call[1] == origin], before + [(resolvers[0].ipv4, origin)])
                        for resolver in resolvers:
                            self.assertTrue(any(call["name"] == "sf.fixture.example." for call in resolver.calls))

    def test_prepared_deployments_and_native_clients(self):
        dns_upstreams = tomllib.loads((ROOT / "data/network/dns-upstreams.toml").read_text())
        inventory = self.inventory()
        inventory["exits"]["west-native"]["udp"] = False
        inventory["subscriptions"]["primary"]["name"] = "个人网络 (iPhone)"
        inventory["subscriptions"]["primary"]["groups"]["hideme"] = {"exits": ["west-native", "edge-native"]}
        vps = model.Inventory(inventory)

        # Diagnose a declaration before producing any deployable material.
        broken = copy.deepcopy(inventory)
        broken["exits"]["edge-native"]["options"] = {"password": {"secret": "missing-private-reference"}}
        for document, location in (
            (yaml.safe_dump(broken), "exits.edge-native.options.password.secret"),
            ("nodes: [\n  private-unfinished-value:\n", "line 3, column 1"),
        ):
            with tempfile.TemporaryDirectory() as temp:
                result = subprocess.run([sys.executable, str(ROOT / "scripts/vps/prepare.py")],
                                        input=document, text=True, cwd=temp, capture_output=True)
                self.assertEqual(result.returncode, 2)
                self.assertIn(location, result.stderr)
                self.assertNotIn("missing-private-reference", result.stderr)
                self.assertNotIn("private-unfinished-value", result.stderr)
                self.assertFalse((Path(temp) / "tmp/vps").exists())

        def check_clients(directory, mode):
            provider = json.loads((directory / "linux.json").read_text())
            title = json.loads((directory / "metadata.json").read_text())["name"]
            tags = {node["tag"] for node in provider["outbounds"]}
            self.assertEqual(len(tags), len(provider["outbounds"]))
            decoded = []
            for line in base64.b64decode((directory / "shadowrocket.txt").read_text()).decode().splitlines():
                uri = urllib.parse.urlsplit(line)
                parameters = urllib.parse.parse_qs(uri.query)
                self.assertEqual(parameters["allowInsecure" if uri.scheme == "trojan" else "insecure"], ["0"])
                decoded.append({
                    "type": uri.scheme, "tag": urllib.parse.unquote(uri.fragment),
                    "server": uri.hostname, "server_port": uri.port,
                    "password": urllib.parse.unquote(uri.username),
                    "tls": {"enabled": True, "server_name": parameters["sni"][0]},
                })
                if mode == "trojan-chain":
                    self.assertEqual(parameters["chain"], ["CHAIN"])
                    decoded[-1]["detour"] = "CHAIN"
            self.assertEqual({node["type"] for node in decoded}, {"hysteria2" if mode == "hy2" else "trojan"})
            self.assertEqual(decoded, provider["outbounds"])
            mobile = json.loads((directory / "sing-box.json").read_text())
            cache = mobile["experimental"]["cache_file"]
            self.assertTrue(cache["enabled"])
            self.assertEqual(cache["cache_id"], "primary")
            self.assertEqual(mobile["http_clients"], [{"tag": "rule-set"}])
            self.assertEqual(mobile["route"]["default_domain_resolver"], "dns-direct-0")
            for rule_set in mobile["route"]["rule_set"]:
                self.assertEqual(rule_set["http_client"], "rule-set", rule_set["tag"])
            tun = mobile["inbounds"][0]
            self.assertEqual(tun["type"], "tun")
            self.assertEqual(tun["address"], ["198.18.0.1/30"])
            self.assertEqual(tun["exclude_package"], ["org.kde.kdeconnect_tp"])
            tun_network = ipaddress.ip_interface(tun["address"][0]).network
            excluded = {ipaddress.ip_network(prefix) for prefix in tun["route_exclude_address"]}
            for network in excluded:
                self.assertFalse(network.is_loopback, f"Android VpnService cannot exclude loopback route {network}")
                self.assertFalse(network.overlaps(tun_network), f"{network} overlaps {tun_network}")
            self.assertEqual([node for node in mobile["outbounds"] if node["tag"] in tags], decoded)
            self.assertFalse(any(
                rule.get("action") == "resolve" and (
                    rule.get("ip_is_private") or "geoip-cn" in rule.get("rule_set", [])
                )
                for rule in mobile["route"]["rules"]
            ))
            self.assertTrue(any(
                rule.get("action") == "resolve" and rule.get("domain_suffix") == ["cn"]
                for rule in mobile["route"]["rules"]
            ))
            config = directory / "sing-box.json"
            if mode == "trojan-chain":
                local = directory / "chain.json"
                local.write_text(json.dumps({"outbounds": [{"type": "socks", "tag": "CHAIN",
                                                            "server": "127.0.0.1", "server_port": 1080}]}))
                merged = directory / "merged.json"
                subprocess.run([CLIENT_SING_BOX, "merge", str(merged), "-c", str(config), "-c", str(local)], check=True)
                config = merged
            subprocess.run([CLIENT_SING_BOX, "check", "-c", str(config)], check=True)
            full = (directory / "shadowrocket.conf").read_text()
            separate = (directory / "shadowrocket-config.conf").read_text()
            proxy_section = full.partition("[Proxy]\n")[2].partition("\n[Proxy Group]")[0]
            proxies = dict(line.split(" = ", 1) for line in proxy_section.splitlines() if line)
            self.assertEqual(set(proxies), tags)
            for node in decoded:
                protocol, server, port, *options = proxies[node["tag"]].split(", ")
                self.assertEqual((protocol, server, int(port)), (node["type"], node["server"], node["server_port"]))
                options = dict(option.split("=", 1) for option in options)
                self.assertEqual(json.loads(options["password"]), node["password"])
                self.assertEqual(options["sni"], node["tls"]["server_name"])
                self.assertEqual(options["skip-cert-verify"], "false")
                expected_udp = "false" if node["tag"] in provider["exits"]["west-native"]["paths"] else "true"
                self.assertEqual(options["udp-relay"], expected_udp)
                self.assertEqual(options.get("chain"), node.get("detour"))
            rule_section = full.partition("[Rule]\n")[2]
            self.assertEqual(rule_section, separate.partition("[Rule]\n")[2])
            rules = [line for line in rule_section.splitlines() if line and not line.startswith("#")]
            final = mobile["route"]["final"]
            self.assertEqual(rules[0], "DST-PORT,53,REJECT")
            self.assertEqual(rules[-2:], [f"DOMAIN-KEYWORD,.,{final}", f"FINAL,{final}"])
            payment = next(rule for rule in mobile["route"]["rules"] if "geosite-paypal" in rule.get("rule_set", []))
            payment_dns = next(rule for rule in mobile["dns"]["rules"] if "geosite-paypal" in rule.get("rule_set", []))
            self.assertEqual((payment["outbound"], payment_dns["server"]), ("hideme", "dns-hideme"))
            self.assertTrue(any(line.endswith("/paypal.conf,hideme") for line in full.splitlines()))
            native = {n["tag"]: n for n in mobile["outbounds"] if n["type"] in {"selector", "urltest"}}
            tests = {name: set(n["outbounds"]) for name, n in native.items() if n["type"] == "urltest"}
            self.assertEqual(len(tests), len(set(map(frozenset, tests.values()))))
            for name, binding in provider["groups"].items():
                if isinstance(binding, str):
                    self.assertNotIn(name, native)
                    continue
                allowed = {p for e in binding["exits"] for p in provider["exits"][e]["paths"]}
                self.assertEqual(set(native[name]["outbounds"]) & tags, allowed)
                default = native[name]["default"]
                expected = set(provider["exits"][binding["default"]]["paths"]) if "default" in binding else allowed
                self.assertEqual(tests.get(default, {default}), expected)
            for config, embedded in ((full, True), (separate, False)):
                settings = configparser.ConfigParser(interpolation=None)
                settings.read_string(config.partition("\n[Proxy")[0])
                general = settings["General"]
                shadowrocket_routes = (
                    ipaddress.ip_network(prefix.strip()) for prefix in general["tun-excluded-routes"].split(",")
                )
                self.assertEqual(excluded, set(ipaddress.collapse_addresses(
                    net for net in shadowrocket_routes if not net.is_loopback
                )))
                for setting, group, protocol, default_port, fragment in (
                    ("direct-dns-server", "direct", "https", 443, ""),
                    ("dns-server", "proxy", "https", 443, "proxy"),
                    ("fallback-dns-server", "proxy", "tls", 853, "proxy"),
                ):
                    urls = [urllib.parse.urlsplit(url.strip()) for url in general[setting].split(",")]
                    actual = [(url.scheme, url.hostname, url.port or default_port, url.path, url.fragment)
                              for url in urls]
                    expected = [(protocol, item["address"], item["port"], item.get("path", ""), fragment)
                                for item in dns_upstreams[group] if item["protocol"] == protocol]
                    self.assertEqual(actual, expected, setting)
                group_section = config.partition("[Proxy Group]\n")[2].partition("\n[Rule]")[0]
                groups = dict(line.split(" = ", 1) for line in group_section.splitlines() if line)
                self.assertEqual(set(groups), set(native))
                for name, node in native.items():
                    members = groups[name].split(", ")
                    expected = set(node["outbounds"]) & tags
                    if embedded:
                        self.assertEqual(set(members) & tags, expected)
                    else:
                        self.assertIn(title, members)
                        pattern = next(v.split("=", 1)[1] for v in members if v.startswith("policy-regex-filter="))
                        self.assertEqual({tag for tag in tags if re.fullmatch(pattern, tag)}, expected)
                    if name in tests:
                        self.assertTrue({"interval=600", "timeout=5", "tolerance=0", "hidden=1"} <= set(members))
                    else:
                        self.assertIn("policy-select-name=" + node["default"], members)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "tmp/vps"
            subprocess.run([sys.executable, str(ROOT / "scripts/vps/prepare.py")],
                           input=yaml.safe_dump(inventory), text=True, cwd=temp, check=True)
            metadata = json.loads((root / "metadata.json").read_text())
            provider = json.loads((root / "subscriptions/primary/linux.json").read_text())
            for artifact in root.rglob("*"):
                if artifact.is_file():
                    self.assertNotIn(inventory["subscriptions"]["primary"]["key"], artifact.read_text())
            for value in [*vps.secrets.values(), *(path["password"] for path in provider["outbounds"])]:
                self.assertNotIn(value, (root / "metadata.json").read_text())
            for name in vps.nodes:
                release = metadata["nodes"][name]["release"]
                server = root / "nodes" / name / release / "proxy.json"
                self.assertEqual(server.stat().st_mode & 0o777, 0o600)
                other = "west" if name == "edge" else "edge"
                for protocol in ("trojan", "hysteria2"):
                    self.assertNotIn(vps.password("primary", f"{other}-native", protocol), server.read_text())
            for mode in model.MODES:
                with self.subTest(mode=mode):
                    check_clients(root / "subscriptions/primary" / ("" if mode == "hy2" else mode), mode)

            # Publishing an additional exit and changing subscription presentation preserve existing passwords.
            revised = copy.deepcopy(inventory)
            subscription = revised["subscriptions"].pop("primary")
            revised["subscriptions"]["personal"] = subscription
            subscription.pop("name")
            subscription["path"] = "/7ae7d48e-6d6c-4b0d-b108-72eb8c20ed7b"
            subscription["entries"].reverse()
            subscription["groups"]["proxy"]["default"] = "west-native"
            revised["exits"]["edge-extra"] = {"nodes": ["edge"], "type": "native"}
            subscription["exits"].append("edge-extra")
            with tempfile.TemporaryDirectory() as regenerated:
                subprocess.run([sys.executable, str(ROOT / "scripts/vps/prepare.py")],
                               input=yaml.safe_dump(revised), text=True, cwd=regenerated, check=True)
                updated = json.loads((Path(regenerated) / "tmp/vps/subscriptions/personal/linux.json").read_text())
                self.assertEqual(json.loads((Path(regenerated) / "tmp/vps/subscriptions/personal/metadata.json").read_text())["name"],
                                 "personal")
                passwords = {path["tag"]: path["password"] for path in updated["outbounds"]}
                for path in provider["outbounds"]:
                    self.assertEqual(passwords[path["tag"]], path["password"])

            # Exercise the certificate Worker's upstream boundary with generated bindings.
            subprocess.run(["node", "--test", str(ROOT / "tests/integration/vps-workers.mjs")],
                           env=os.environ | {"VPS_DIRECTORY": str(root)}, check=True)
            key, cert = root / "https.key", root / "https.crt"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                            "-keyout", str(key), "-out", str(cert), "-days", "1",
                            "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1"],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            tls = ssl.create_default_context(cafile=str(cert))
            with (root / "wrangler.log").open("w") as log:
                with PortReservations() as reserved:
                    port = reserved.reserve()
                    command = ["wrangler", "dev", "--local", "--ip", "127.0.0.1", "--port", str(port),
                               "--local-protocol=https", "--https-key-path", str(key), "--https-cert-path", str(cert),
                               "--inspector-port", "0", "--show-interactive-dev-session=false"]
                process = subprocess.Popen(command,
                                           cwd=root / "workers/subscriptions", stdout=log, stderr=log,
                                           env=os.environ | {"CI": "true", "WRANGLER_SEND_METRICS": "false", "HOME": temp})
                try:
                    route = "/68097ddf-1b6a-4847-a754-c29194e6f69c"
                    url = f"https://127.0.0.1:{port}{route}" + vps.subscriptions["primary"]["path"]
                    request = urllib.request.Request(url + "?client=linux", headers={"User-Agent": "Shadowrocket/2.2"})
                    deadline = time.monotonic() + 30
                    while True:
                        self.assertIsNone(process.poll(), (root / "wrangler.log").read_text())
                        try:
                            with urllib.request.urlopen(request, timeout=5, context=tls) as response:
                                self.assertEqual(json.load(response), vps.provider("primary"))
                                self.assertEqual(response.headers["Cache-Control"], "private, no-store")
                            break
                        except urllib.error.HTTPError:
                            self.fail((root / "wrangler.log").read_text())
                        except OSError:
                            if time.monotonic() > deadline:
                                self.fail((root / "wrangler.log").read_text())
                            time.sleep(0.1)
                    for agent, filename in (
                        ("SFA (sing-box 1.14; language en_US)", "sing-box.json"),
                        ("SFI (sing-box 1.14; language en_US)", "sing-box.json"),
                        ("Shadowrocket/2.2", "shadowrocket.conf"),
                    ):
                        with self.subTest(agent=agent):
                            request = urllib.request.Request(url, headers={"User-Agent": agent})
                            with urllib.request.urlopen(request, timeout=15, context=tls) as response:
                                self.assertEqual(response.read().decode(), (root / "subscriptions/primary" / filename).read_text())
                    for mode in model.MODES:
                        directory = root / "subscriptions/primary" / ("" if mode == "hy2" else mode)
                        title = json.loads((directory / "metadata.json").read_text())["name"]
                        for client, filename in (("linux", "linux.json"), ("sing-box", "sing-box.json"),
                                                 ("shadowrocket", "shadowrocket.conf"),
                                                 ("shadowrocket-subscribe", "shadowrocket.txt"),
                                                 ("shadowrocket-config", "shadowrocket-config.conf")):
                            request = urllib.request.Request(f"{url}?client={client}&mode={mode}", headers={"User-Agent": "SFI"})
                            with urllib.request.urlopen(request, timeout=15, context=tls) as response:
                                self.assertEqual(response.read().decode(), (directory / filename).read_text())
                                if client in {"shadowrocket", "shadowrocket-config", "sing-box"}:
                                    suffix = Path(filename).suffix
                                    basename = "primary" if mode == "hy2" else f"primary-{mode}"
                                    self.assertEqual(response.headers["Content-Disposition"],
                                                     f'attachment; filename="{basename}{suffix}"; filename*=UTF-8\'\'' +
                                                     urllib.parse.quote(title + suffix, safe=""))
                    # The static-asset binding is reachable only through the subscription handler,
                    # and unknown UUIDs return 404 even when query parameters are invalid.
                    for probe_url in (
                        url + "/linux.json",
                        f"https://127.0.0.1:{port}{route}/00000000-0000-4000-8000-000000000000?client=invalid",
                        f"https://127.0.0.1:{port}{route}/00000000-0000-4000-8000-000000000000?client=linux&mode=invalid",
                    ):
                        with self.assertRaises(urllib.error.HTTPError) as denied:
                            urllib.request.urlopen(probe_url, timeout=15, context=tls)
                        self.assertEqual(denied.exception.code, 404)
                        denied.exception.close()
                except BaseException:
                    print((root / "wrangler.log").read_text(), file=sys.stderr)
                    raise
                finally:
                    process.terminate()
                    process.wait(timeout=10)

    def test_authenticated_trojan_and_hysteria2(self):
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
            root = Path(temp)
            key, cert = certificate(root)
            origin = stack.enter_context(http_server())
            inventory = self.inventory()
            calls = {}
            for exit_id in ("edge-native", "edge-socks"):
                socks, calls[exit_id] = stack.enter_context(socks_server([], origin))
                inventory["exits"][exit_id] = {"nodes": ["edge"], "type": "socks",
                                               "options": {"server": "127.0.0.1", "server_port": socks}}
            primary = inventory["subscriptions"]["primary"]
            primary["entries"] = ["edge"]
            primary["exits"] = list(calls)
            primary["groups"] = {"proxy": {"exits": list(calls), "default": "edge-native"}}
            inventory["subscriptions"]["guest"] = {
                "path": "/7ae7d48e-6d6c-4b0d-b108-72eb8c20ed7b", "key": "b6" * 32,
                "entries": ["edge"], "exits": ["edge-socks"], "groups": {"proxy": {"exits": ["edge-socks"]}},
            }
            reserved = stack.enter_context(PortReservations())
            ports = {"trojan": reserved.reserve(), "hysteria2": reserved.reserve(UDP)}
            front, front_calls = stack.enter_context(socks_server(ports["trojan"], []))
            server_root = root / "server"
            server_root.mkdir()
            log = stack.enter_context((server_root / "sing-box.log").open("w"))
            client_root = root / "client"
            client_root.mkdir()
            expected = {exit_id: [] for exit_id in calls}

            def connect(path):
                outbound = copy.deepcopy(path)
                outbound.update(server="127.0.0.1", server_port=ports[path["type"]],
                                tls={"enabled": True, "server_name": "resolver.test", "certificate_path": str(cert)})
                with PortReservations() as client_ports:
                    mixed = client_ports.reserve()
                    client = {"inbounds": [{"type": "socks", "listen": "127.0.0.1", "listen_port": mixed}],
                              "outbounds": [outbound]}
                    if outbound.get("detour") == "CHAIN":
                        client["outbounds"].append({"type": "socks", "tag": "CHAIN", "server": "127.0.0.1", "server_port": front})
                    (client_root / "network.json").write_text(json.dumps(client))
                with (client_root / "sing-box.log").open("w") as client_log, proxy_process(CLIENT_SING_BOX, client_root, client_log, mixed):
                    return socks_http(mixed, "198.51.100.1", origin)

            def check_revoked(path):
                if path["type"] == "trojan":
                    # Trojan closes the TLS stream after the SOCKS handshake.
                    start = (server_root / "sing-box.log").stat().st_size
                    with self.assertRaisesRegex(EOFError, "^connection closed without an HTTP response$"):
                        connect(path)
                    events = (server_root / "sing-box.log").read_bytes()[start:].decode()
                    protocol, reason = "inbound/trojan", "bad request: fallback disabled"
                else:
                    with self.assertRaisesRegex(OSError, "^SOCKS connection rejected$"):
                        connect(path)
                    events = (client_root / "sing-box.log").read_text()
                    protocol, reason = "outbound/hysteria2", "authentication failed"
                self.assertTrue(any(protocol in line and reason in line for line in events.splitlines()), path["tag"])
                self.assertEqual(calls, expected)

            previous = None
            for subscription_key in (primary["key"], "a5" * 32):
                primary["key"] = subscription_key
                vps = model.Inventory(inventory)
                server = vps.server("edge")
                for inbound in server["inbounds"]:
                    inbound.update(listen="127.0.0.1", listen_port=ports[inbound["type"]],
                                   tls={"enabled": True, "certificate_path": str(cert), "key_path": str(key)})
                (server_root / "network.json").write_text(json.dumps(server))
                providers = {name: {mode: vps.provider(name, mode) for mode in model.MODES} for name in inventory["subscriptions"]}
                reserved.close()
                with proxy_process(SERVER_SING_BOX, server_root, log, ports["trojan"], tls_cert=cert):
                    if previous:
                        providers["guest"] = previous["guest"]
                    for name, subscription in inventory["subscriptions"].items():
                        for exit_id in subscription["exits"]:
                            for mode, provider in providers[name].items():
                                path = next(p for p in provider["outbounds"] if p["tag"] in provider["exits"][exit_id]["paths"])
                                with self.subTest(subscription=name, path=path["tag"], rotated=previous is not None):
                                    front_calls.clear()
                                    self.assertEqual(connect(path), "proxy")
                                    self.assertEqual(front_calls, [("127.0.0.1", ports["trojan"])] if mode == "trojan-chain" else [])
                                    expected[exit_id].append(("198.51.100.1", origin))
                                    self.assertEqual(calls, expected)
                                    if previous and name == "primary" and mode in ("hy2", "trojan"):
                                        old = next(p for p in previous[name][mode]["outbounds"] if p["tag"] == path["tag"])
                                        check_revoked(path | {"password": old["password"]})
                previous = providers
            self.assertEqual(calls, expected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--server-sing-box", default=SERVER_SING_BOX)
    parser.add_argument("--client-sing-box", default=CLIENT_SING_BOX)
    args, remaining = parser.parse_known_args()
    SERVER_SING_BOX, CLIENT_SING_BOX = args.server_sing_box, args.client_sing_box
    unittest.main(argv=[sys.argv[0], *remaining])
