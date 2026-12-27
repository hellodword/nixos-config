"""Explain the active generation and probe its loopback DNS and SOCKS listeners."""
from functools import lru_cache
import ipaddress
import json
import re
import socket
import ssl
import struct
import subprocess
import sys
import time
from urllib.parse import urlsplit

import boot_veto
import dns_policy
import domain_policy
import ipv6
import policy_state
import public_status


def parse_target(value):
    if any(c.isspace() or not c.isprintable() for c in value):
        raise ValueError("invalid whitespace in target")
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        return "", str(address), 443
    explicit = "://" in value
    parsed = urlsplit(value if explicit else "//" + value)
    if (not parsed.hostname or parsed.username is not None or parsed.netloc.endswith(":")
            or parsed.port == 0 or (not explicit and (parsed.path or parsed.query or parsed.fragment))):
        raise ValueError("expected DOMAIN, IP, HOST:PORT or URL")
    host = parsed.hostname.removesuffix(".")
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        host = host.encode("idna").decode().lower()
        if len(host) > 253 or not all(re.fullmatch(r"[a-z0-9_-]{1,63}", part) for part in host.split(".")):
            raise ValueError("invalid domain name") from None
    return parsed.scheme.lower(), host, parsed.port or 443


def values(rule, name):
    value = rule.get(name, [])
    return value if isinstance(value, list) else [value]


def regex_matches(rules, host, tool):
    def expressions(rule):
        yield from values(rule, "domain_regex")
        for child in rule.get("rules", []):
            yield from expressions(child)
    patterns = sorted({pattern for rule in rules for pattern in expressions(rule)})
    if not patterns or not host:
        return set()
    match = subprocess.run([tool, "--match", host], input=json.dumps(patterns), text=True,
                           capture_output=True, timeout=10, check=True)
    return set(json.loads(match.stdout))


class Matcher:
    def __init__(self, target, route, config):
        scheme, host, self.port = target
        self.protocol = {"https": "tls"}.get(scheme, scheme)
        try:
            self.addresses = (ipaddress.ip_address(host),)
            self.domain = ""
        except ValueError:
            self.domain, self.addresses = host, ()
        self.sing_box = config["sing_box"]
        self.sets = {s["tag"]: s for s in route.get("rule_set", [])}
        self.patterns = regex_matches([*route["rules"], *self.sets.values()], self.domain, config["regexTool"])
        self.unavailable = set()

    @lru_cache(maxsize=None)
    def matches_set(self, tag, addresses):
        definition = self.sets[tag]
        if definition.get("type", "inline") == "inline":
            return any(self.matches(child) for child in definition["rules"])
        if definition["type"] == "local":
            for value in filter(None, [self.domain, *addresses]):
                check = subprocess.run([self.sing_box, "--disable-color", "rule-set", "match",
                                        "--format", definition["format"], definition["path"], str(value)],
                                       timeout=10, capture_output=True, text=True, check=True)
                if "match rules." in check.stdout + check.stderr:
                    return True
        else:
            self.unavailable.add(tag)
        return False

    def matches(self, rule):
        if rule.get("type") == "logical":
            operator = all if rule["mode"] == "and" else any
            matched = operator(self.matches(child) for child in rule["rules"])
        else:
            matched = self.conditions(rule)
        return not matched if rule.get("invert") else matched

    def conditions(self, rule):
        host = self.domain
        if "network" in rule and "tcp" not in values(rule, "network"):
            return False
        if "protocol" in rule and self.protocol not in values(rule, "protocol"):
            return False
        if "inbound" in rule and "mixed" not in values(rule, "inbound"):
            return False
        if "port" in rule or "port_range" in rule:
            ranges = (pair.split(":") for pair in values(rule, "port_range"))
            if self.port not in values(rule, "port") and not any(
                    int(lo or 0) <= self.port <= int(hi or 65535) for lo, hi in ranges):
                return False
        if "ip_version" in rule and not any(ip.version == rule["ip_version"] for ip in self.addresses):
            return False
        if "rule_set" in rule and not any(self.matches_set(tag, self.addresses) for tag in values(rule, "rule_set")):
            return False
        if (domain_policy.DOMAIN_FIELDS | {"ip_cidr", "ip_is_private"}) & rule.keys():
            return bool(host and (
                host in values(rule, "domain")
                or any(host == suffix or host.endswith("." + suffix.lstrip("."))
                       for suffix in values(rule, "domain_suffix"))
                or any(word in host for word in values(rule, "domain_keyword"))
                or self.patterns.intersection(values(rule, "domain_regex"))
            ) or any(
                (rule.get("ip_is_private") and ip.is_private and not ip.is_reserved
                 and ip not in ipaddress.ip_network("2001:2::/48"))
                or any(ip in ipaddress.ip_network(cidr, strict=False) for cidr in values(rule, "ip_cidr"))
                for ip in self.addresses
            ))
        return not any(field.startswith(("source_", "process_", "user", "package_")) for field in rule)

    def decision(self, summary, rules, real=()):
        for item in summary["rules"]:
            rule = rules[item["rule"]]
            if not self.matches(rule):
                continue
            if rule.get("action") == "resolve":
                if self.domain:
                    self.addresses = tuple(real)
                continue
            if rule.get("action", "route") in {"route", "reject"}:
                return item["rule"], item["outbound"]
        return summary["final_source"], summary["final"]


def lookup(host, kind, port):
    import dns.exception
    import dns.message
    import dns.query
    import dns.rcode
    start = time.monotonic()
    addresses = []
    try:
        query = dns.message.make_query(host + ".", kind)
        reply, _ = dns.query.udp_with_fallback(query, "127.0.0.1", port=port, timeout=6)
        answers = []
        for rrset in reply.answer:
            for record in rrset:
                if hasattr(record, "address"):
                    addresses.append(ipaddress.ip_address(record.address))
                    answers.append(f"{record.address} TTL={rrset.ttl}")
        text = ", ".join(answers) or dns.rcode.to_text(reply.rcode())
        failed = reply.rcode() not in (dns.rcode.NOERROR, dns.rcode.NXDOMAIN)
    except (OSError, EOFError, dns.exception.DNSException) as error:
        text, failed = str(error), True
    return f"{text} ({(time.monotonic() - start) * 1000:.1f}ms)", addresses, failed


def connect(target, mixed_port):
    scheme, host, port = target
    started = time.monotonic()
    read = boot_veto._recv_exact
    with socket.create_connection(("127.0.0.1", mixed_port), timeout=8) as stream:
        stream.sendall(b"\x05\x01\x00")
        if read(stream, 2) != b"\x05\x00":
            raise RuntimeError("SOCKS5 authentication failed")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            destination = bytes([3, len(host)]) + host.encode("ascii")
        else:
            destination = bytes([1 if address.version == 4 else 4]) + address.packed
        stream.sendall(b"\x05\x01\x00" + destination + struct.pack("!H", port))
        version, code, reserved, kind = read(stream, 4)
        if version != 5 or code or reserved or kind not in (1, 3, 4):
            raise RuntimeError(f"SOCKS5 CONNECT rejected (reply {code})")
        length = read(stream, 1)[0] if kind == 3 else {1: 4, 4: 16}[kind]
        read(stream, length + 2)
        print(f"SOCKS5h :{mixed_port} CONNECT {dns_policy.endpoint(host, port)} "
              f"{(time.monotonic() - started) * 1000:.1f}ms")
        if scheme in {"https", "tls"} or port in {443, 853}:
            context = ssl.create_default_context()
            started = time.monotonic()
            with context.wrap_socket(stream, server_hostname=host) as tls:
                print(f"TLS {tls.version()} {tls.cipher()[0]} {(time.monotonic() - started) * 1000:.1f}ms")


def trace(target, do_connect, config, root):
    current = (root / "current").resolve(strict=True)
    summary = policy_state.read(current / "summary.json")
    network = policy_state.read(current / "network.json")
    groups = policy_state.read(current / "dns-groups.json")
    route = network["route"]
    matcher = Matcher(target, route, config)
    # The assembler prepends transport and sniff rules before the ordered
    # connection fragments. Shared DNS rules have the same source identifiers.
    connection = summary["connection"]
    count = len(connection["rules"])
    rules = {item["rule"]: rule for item, rule in
             zip(connection["rules"], route["rules"][len(route["rules"]) - count:], strict=True)}
    host = target[1]
    print("Target      " + dns_policy.endpoint(host, target[2]))
    real = []
    failed = False
    if matcher.domain:
        location, outbound = matcher.decision(summary, rules)
        group = {"direct": "cn", "proxy": "global"}.get(outbound, outbound)
        excluded = policy_state.read(current / "fakeip-exclude.json")
        if outbound in {"private", "reject", "tailnet"}:
            fake = "local"
        else:
            fake = "excluded" if excluded is None or matcher.matches(excluded) else "allocated"
        print(f"DNS         {location} → {outbound}  pool={groups.get(group, group)}  FakeIP={fake}")
        ports = {s["tag"]: s.get("server_port") for s in network["dns"]["servers"]}
        client_port, front = ports.get("dns-client", 5302), ports.get("dns-policy", 5300)
        only4 = policy_state.read(current / "ipv6-mode.json")
        ipv4_only = only4["ipv4_only"] if only4 else ipv6.ipv4_only(root)
        for kind in (["A"] if ipv4_only else ["A", "AAAA"]):
            client, _, first_error = lookup(host, kind, client_port)
            answer, addresses, second_error = lookup(host, kind, front)
            real.extend(addresses)
            failed |= first_error or second_error
            print(f"{kind:<11} client :{client_port}  {client}  |  real :{front}  {answer}")
    else:
        print("DNS         IP literal  FakeIP=local")
    location, outbound = matcher.decision(connection, rules, real)
    binding = public_status.metadata(root).get(outbound, {})
    selected = binding.get("target", outbound)
    print(f"Connection  {location} → {outbound}" + (f" → {selected}" if selected != outbound else ""))
    nodes = public_status.proxies(root, config.get("clash_port"))
    active, delay = public_status.selection(nodes, selected)
    if active:
        print("Active      " + active + (f" · {delay}ms" if delay else ""))
    if matcher.unavailable:
        print("Static match excludes remote rule sets: " + ", ".join(sorted(matcher.unavailable)), file=sys.stderr)
    if do_connect:
        mixed = next(i["listen_port"] for i in network["inbounds"] if i["tag"] == "mixed")
        try:
            connect(target, mixed)
        except (OSError, RuntimeError) as error:
            print(f"net trace: CONNECT failed: {error}", file=sys.stderr)
            return 1
    return int(failed)
