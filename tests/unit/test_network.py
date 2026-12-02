"""Network input ownership, physical egress and configuration transitions."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.support import load_script

renderer = load_script("network/render.py")
underlay = load_script("network/underlay.py")
compiler = load_script("network/domain_policy.py")
lockdown = load_script("network/lockdown.py")
run_excluded = load_script("network/run_excluded.py")
ipv6_mod = load_script("network/ipv6.py")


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

    def test_dnsdist_annotate_emits_valid_json(self):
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
        self.assertIn('message:setExtra(\'{"response_source":"\' .. source .. \'"}\')', rendered)
        self.assertEqual(plan["aliases"], {"cn": "cn", "global": "cn"})

        tunneled_plan = dns_policy.plan_resolvers(config | {"tunnelGroups": ["global"]})
        self.assertEqual(tunneled_plan["aliases"], {"cn": "cn", "global": "global"})
        self.assertEqual({t["outbound"] for t in tunneled_plan["transports"]}, {"proxy"})
        self.assertEqual(len(tunneled_plan["transports"]), 2)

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
