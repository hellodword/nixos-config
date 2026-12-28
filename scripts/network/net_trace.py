"""Compare :5302 FakeIP vs :5300 real DNS and probe live :10800 routing."""
import ipaddress
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit
import dns_policy
import ipv6
import policy_state
import public_status
FAKE_NETS = (ipaddress.ip_network("198.18.0.0/15"), ipaddress.ip_network("2001:2::/48"))
def parse_target(value):
    if any(c.isspace() or not c.isprintable() for c in value):
        raise ValueError("invalid whitespace in target")
    try:
        return "", str(ipaddress.ip_address(value)), 443
    except ValueError:
        explicit = "://" in value
        u = urlsplit(value if explicit else "//" + value)
    if not u.hostname or u.username is not None or u.netloc.endswith(":") or u.port == 0 or (not explicit and (u.path or u.query or u.fragment)):
        raise ValueError("expected DOMAIN, IP, HOST:PORT or URL")
    host = u.hostname.removesuffix(".")
    try:
        return u.scheme.lower(), str(ipaddress.ip_address(host)), u.port or 443
    except ValueError:
        host = host.encode("idna").decode().lower()
        if len(host) > 253 or not all(re.fullmatch(r"[a-z0-9_-]{1,63}", p) for p in host.split(".")):
            raise ValueError("invalid domain name") from None
        return u.scheme.lower(), host, u.port or 443

def lookup(host, kind, port):
    from dns import exception, message, query, rcode
    start, addrs = time.monotonic(), []
    try:
        reply, _ = query.udp_with_fallback(message.make_query(host + ".", kind), "127.0.0.1", port=port, timeout=6)
        recs = [(r.address, rr.ttl) for rr in reply.answer for r in rr if hasattr(r, "address")]
        addrs = [ipaddress.ip_address(a) for a, _ in recs]
        text, failed = ", ".join(f"{a} TTL={t}" for a, t in recs) or rcode.to_text(reply.rcode()), reply.rcode() not in (rcode.NOERROR, rcode.NXDOMAIN)
    except (OSError, EOFError, exception.DNSException) as error:
        text, failed = str(error), True
    return f"{text} ({(time.monotonic() - start) * 1000:.1f}ms)", addrs, failed

def probe_connect(target, mixed, config, root):
    scheme, host, port = target
    curl, proxy, dest = config.get("curl", "curl"), f"socks5h://127.0.0.1:{mixed}", dns_policy.endpoint(host, port)
    t0, matched, err = time.monotonic(), None, ""
    with subprocess.Popen([curl, "-q", "-v", "-sS", "--noproxy", "", "--no-buffer", "--connect-timeout", "8", "--max-time", "10",
                           "--proxy", proxy, f"telnet://{dest}"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as proc:
        try:
            for ln in proc.stderr:
                if "* Opened SOCKS connection " in ln or "* Established connection to " in ln:
                    break
                err = ln.strip() if ln.startswith("curl:") else err
            else:
                raise RuntimeError(err or f"curl exited {proc.wait(timeout=5)}")
            elapsed, deadline = (time.monotonic() - t0) * 1000, time.monotonic() + (1.5 if config.get("clash_port") else 0)
            while proc.poll() is None and time.monotonic() < deadline and not matched:
                try:
                    items = public_status.clash(root, config["clash_port"], "/connections").get("connections") or []
                except (OSError, ValueError, RuntimeError):
                    break
                matched = next((c for c in items if str(c.get("metadata", {}).get("destinationPort")) == str(port)
                                and host in ((c.get("metadata", {}).get("host") or "").lower(), c.get("metadata", {}).get("destinationIP"))), None)
                if not matched:
                    time.sleep(0.025)
        finally:
            proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
    print(f"SOCKS5h     127.0.0.1:{mixed} → {dest}  ({elapsed:.1f}ms)")
    if matched:
        print("Rule        " + " ".join(filter(None, [matched.get("rule"), matched.get("rulePayload")])))
        print("Chains      " + " → ".join(matched.get("chains") or []))
    if scheme == "https":
        t1, res = time.monotonic(), subprocess.run([curl, "-q", "-sS", "--noproxy", "", "-o", "/dev/null", "--connect-timeout", "8", "--max-time", "10", "--proxy", proxy, "-I", f"https://{dest}"], capture_output=True, text=True)
        if res.returncode:
            raise RuntimeError(res.stderr.strip() or f"curl exited {res.returncode}")
        print(f"HTTPS       https://{dest}  ({(time.monotonic() - t1) * 1000:.1f}ms)")

def trace(target, do_connect, config, root):
    current = (root / "current").resolve(strict=True)
    network, (_, host, port), failed = policy_state.read(current / "network.json"), target, False
    print("Target      " + dns_policy.endpoint(host, port))
    try:
        ipaddress.ip_address(host)
        print("DNS         IP literal  FakeIP=none")
    except ValueError:
        ports = {s["tag"]: s.get("server_port") for s in network.get("dns", {}).get("servers", [])}
        only4, rows, client_ips = policy_state.read(current / "ipv6-mode.json"), [], []
        for kind in (["A"] if (only4["ipv4_only"] if only4 else ipv6.ipv4_only(root)) else ["A", "AAAA"]):
            client, c_ips, err1 = lookup(host, kind, ports.get("dns-client", 5302))
            answer, _, err2 = lookup(host, kind, ports.get("dns-policy", 5300))
            client_ips.extend(c_ips)
            failed |= err1 or err2
            rows.append(f"{kind:<11} client :{ports.get('dns-client', 5302)}  {client}  |  real :{ports.get('dns-policy', 5300)}  {answer}")
        fake = "allocated" if any(ip in n for ip in client_ips for n in FAKE_NETS) else ("excluded" if client_ips else "none")
        print("\n".join([f"DNS         FakeIP={fake}", *rows]))
    if do_connect:
        try:
            probe_connect(target, next(i["listen_port"] for i in network["inbounds"] if i["tag"] == "mixed"), config, root)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"net trace: CONNECT failed: {error}", file=sys.stderr)
            return 1
    return int(failed)
