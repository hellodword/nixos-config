#!/usr/bin/env python3
"""Keyless early-boot nftables veto state machine and protected readiness probe."""
import argparse
import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import tempfile
import time

from mullvad_contract import CLIENT4, CLIENT6, CT_MARK_HEX, GATE4, GATE6, INTERFACE, MARK_HEX
import policy_state

TABLE = "site_boot_veto"
ROOT = Path("/run/site-network-policy")
CONFIG = Path("/etc/site-network/ipv6.json")
UNDERLAY_STATE = Path("/run/site-network-underlay/underlay.json")
MODES = ("closed", "lock", "protect")
CRITICAL_UNITS = ("mullvad-daemon.service", "site-dns.service", "sing-box.service")
PROBE_DOMAINS = ("cloudflare.com", "doh.pub")
DEFAULT_DNS_PORT = 5300
PROBE_TIMEOUT = 45.0
LOCAL_MARK_HEX = "0x6c6f636c"
TAILSCALE_MARK_MASK = "0xff0000"
TAILSCALE_MARK_HEX = "0x80000"


def host_config(config_path=CONFIG):
    if not config_path.exists():
        return {"tailscale": False, "tailscaleInterface": "tailscale0", "dnsPort": DEFAULT_DNS_PORT}
    data = json.loads(config_path.read_text(encoding="utf-8"))
    return {
        "tailscale": bool(data.get("tailscale", bool(data.get("tailscalePorts")))),
        "tailscaleInterface": data.get("tailscaleInterface", "tailscale0"),
        "dnsPort": int(data.get("dnsPort", DEFAULT_DNS_PORT)),
    }


def managed_root(root):
    root = Path(root)
    return root == ROOT or (root / "veto-state.json").exists()


def render_ruleset(mode, *, tailscale=False, tailscale_interface="tailscale0"):
    if mode not in MODES:
        raise ValueError(f"invalid boot veto mode: {mode}")
    if mode == "protect":
        return f"""table inet {TABLE}
delete table inet {TABLE}
table inet {TABLE} {{
  chain input {{
    type filter hook input priority 5; policy accept;
  }}
  chain output {{
    type filter hook output priority 5; policy accept;
  }}
  chain forward {{
    type filter hook forward priority 5; policy accept;
  }}
}}
"""

    input_rules = [
        'iifname "lo" accept',
        "meta nfproto ipv4 udp sport 67 udp dport 68 accept",
        "ip6 saddr fe80::/10 ip6 daddr fe80::/10 udp sport 547 udp dport 546 accept",
        "ip6 hoplimit 255 icmpv6 type { nd-router-advert, nd-neighbor-solicit, nd-neighbor-advert, nd-redirect } accept",
        "ip6 saddr { ::, fe80::/10 } icmpv6 type { mld-listener-query, mld-listener-report, mld-listener-done, mld2-listener-report } accept",
    ]
    output_rules = [
        'oifname "lo" accept',
        "meta nfproto ipv4 udp sport 68 udp dport 67 accept",
        "ip6 saddr fe80::/10 ip6 daddr { fe80::/10, ff02::1:2, ff05::1:3 } udp sport 546 udp dport 547 accept",
        "ip6 hoplimit 255 icmpv6 type { nd-router-solicit, nd-neighbor-solicit, nd-neighbor-advert } accept",
        "ip6 saddr { ::, fe80::/10 } icmpv6 type { mld-listener-query, mld-listener-report, mld-listener-done, mld2-listener-report } accept",
    ]
    forward_rules = []

    if mode == "lock":
        interface = json.dumps(tailscale_interface)
        tunnel_interface = json.dumps(INTERFACE)
        input_rules.extend([
            f"meta mark & {TAILSCALE_MARK_MASK} == {TAILSCALE_MARK_HEX} accept",
            f"meta mark {{ {MARK_HEX}, {LOCAL_MARK_HEX} }} accept",
            f"ct mark {CT_MARK_HEX} accept",
            f"iifname {tunnel_interface} ip saddr {GATE4} ip daddr {CLIENT4} icmp type echo-reply accept",
            f"iifname {tunnel_interface} ip6 saddr {GATE6} ip6 daddr {CLIENT6} icmpv6 type echo-reply accept",
        ])
        output_rules.extend([
            f"meta mark & {TAILSCALE_MARK_MASK} == {TAILSCALE_MARK_HEX} accept",
            f"meta mark {{ {MARK_HEX}, {LOCAL_MARK_HEX} }} accept",
            f"ct state established,related ct mark {CT_MARK_HEX} accept",
            f"oifname {tunnel_interface} ip saddr {CLIENT4} ip daddr {GATE4} icmp type echo-request accept",
            f"oifname {tunnel_interface} ip6 saddr {CLIENT6} ip6 daddr {GATE6} icmpv6 type echo-request accept",
        ])
        if tailscale:
            input_rules.extend([
                f"iifname {interface} ip saddr 100.64.0.0/10 accept",
                f"iifname {interface} ip6 saddr fd7a:115c:a1e0::/48 accept",
            ])
            output_rules.extend([
                f"oifname {interface} ip daddr 100.64.0.0/10 accept",
                f"oifname {interface} ip6 daddr fd7a:115c:a1e0::/48 accept",
            ])
        forward_rules.extend([
            "ip6 hoplimit 255 icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } icmpv6 code 0 accept",
            f"ct mark {CT_MARK_HEX} accept",
        ])

    def format_chain(name, rules):
        body = "\n".join(f"    {rule}" for rule in rules)
        if body:
            body = "\n" + body
        return f"  chain {name} {{\n    type filter hook {name} priority 5; policy drop;{body}\n  }}"

    chains = "\n".join([
        format_chain("input", input_rules),
        format_chain("output", output_rules),
        format_chain("forward", forward_rules),
    ])
    return f"table inet {TABLE}\ndelete table inet {TABLE}\ntable inet {TABLE} {{\n{chains}\n}}\n"


def write_private_text(path, content):
    path = Path(path)
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"veto state destination is a symlink: {path}")
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fchmod(handle.fileno(), 0o600)
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_private_text(path):
    path = Path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(f"veto state must be a regular file: {path}")
        return handle.read()


def current_mode(root=ROOT):
    record = policy_state.read(Path(root) / "veto-state.json")
    if isinstance(record, dict) and record.get("mode") in MODES:
        return record["mode"]
    return "closed"


def _resolve_options(tailscale, tailscale_interface, dns_port=None):
    defaults = host_config()
    return (
        defaults["tailscale"] if tailscale is None else bool(tailscale),
        defaults["tailscaleInterface"] if tailscale_interface is None else tailscale_interface,
        defaults["dnsPort"] if dns_port is None else int(dns_port),
    )


def _apply_locked(root, mode, *, tailscale, tailscale_interface, nft="nft", runner=None):
    root = Path(root)
    nft_path = root / "veto-state.nft"
    json_path = root / "veto-state.json"
    ruleset = render_ruleset(mode, tailscale=tailscale, tailscale_interface=tailscale_interface)
    previous = read_private_text(nft_path)
    write_private_text(nft_path, ruleset)
    try:
        if runner is not None:
            runner("-f", "-", data=ruleset)
        else:
            subprocess.run([nft, "-f", str(nft_path)], check=True, capture_output=True, text=True, timeout=30)
    except Exception:
        if previous is None:
            nft_path.unlink(missing_ok=True)
        else:
            write_private_text(nft_path, previous)
        raise
    policy_state.save(json_path, {"mode": mode})
    return ruleset


def apply(root, mode, *, tailscale=None, tailscale_interface=None, nft="nft", runner=None):
    root = Path(root)
    ts_enabled, ts_interface, _ = _resolve_options(tailscale, tailscale_interface)
    with policy_state.locked(root / ".veto.lock"):
        ruleset = _apply_locked(
            root,
            mode,
            tailscale=ts_enabled,
            tailscale_interface=ts_interface,
            nft=nft,
            runner=runner,
        )
    refresh_status(root)
    return ruleset


def refresh_status(root):
    if managed_root(root):
        import public_status
        public_status.refresh(root)


def downgrade_from_protect(root=ROOT, *, tailscale=None, tailscale_interface=None, nft="nft", runner=None):
    root = Path(root)
    if not root.exists():
        return False
    ts_enabled, ts_interface, _ = _resolve_options(tailscale, tailscale_interface)
    with policy_state.locked(root / ".veto.lock"):
        if current_mode(root) != "protect":
            return False
        _apply_locked(
            root,
            "lock",
            tailscale=ts_enabled,
            tailscale_interface=ts_interface,
            nft=nft,
            runner=runner,
        )
    refresh_status(root)
    return True


def sync_if_managed(root, mode, *, tailscale=None, tailscale_interface=None, nft="nft", runner=None):
    if not managed_root(root):
        return None
    return apply(root, mode, tailscale=tailscale, tailscale_interface=tailscale_interface, nft=nft, runner=runner)


def build_dns_query(domain, txid=None):
    labels = [label.encode("ascii") for label in domain.strip(".").split(".") if label]
    if not labels or any(len(label) > 63 for label in labels):
        raise ValueError(f"invalid probe domain: {domain}")
    if txid is None:
        txid = int.from_bytes(os.urandom(2), "big")
    qname = b"".join(bytes([len(label)]) + label for label in labels) + b"\x00"
    header = struct.pack("!HHHHHH", txid, 0x0100, 1, 0, 0, 0)
    return txid, header + qname + struct.pack("!HH", 1, 1)


def _skip_dns_name(wire, offset):
    jumps = 0
    while True:
        if offset >= len(wire):
            raise ValueError("truncated DNS name")
        length = wire[offset]
        if length == 0:
            return offset + 1
        if (length & 0xC0) == 0xC0:
            if offset + 1 >= len(wire):
                raise ValueError("truncated DNS compression pointer")
            return offset + 2
        if length & 0xC0:
            raise ValueError("invalid DNS label length")
        offset += 1 + length
        jumps += 1
        if jumps > 128:
            raise ValueError("DNS name exceeds maximum label count")


def validate_dns_reply(wire, expected_txid):
    if len(wire) < 12:
        return False
    rx_id, flags, qdcount, ancount, _nscount, _arcount = struct.unpack("!HHHHHH", wire[:12])
    if rx_id != expected_txid:
        return False
    if not (flags & 0x8000) or (flags & 0x000F) != 0 or ancount < 1:
        return False
    try:
        offset = 12
        for _ in range(qdcount):
            offset = _skip_dns_name(wire, offset)
            if offset + 4 > len(wire):
                return False
            offset += 4
        has_answer = False
        for _ in range(ancount):
            offset = _skip_dns_name(wire, offset)
            if offset + 10 > len(wire):
                return False
            rtype, rclass, _ttl, rdlength = struct.unpack("!HHIH", wire[offset : offset + 10])
            offset += 10
            if offset + rdlength > len(wire):
                return False
            if rtype == 1 and rclass == 1 and rdlength == 4:
                has_answer = True
            offset += rdlength
    except ValueError:
        return False
    return has_answer


def _recv_exact(sock, size):
    chunks = bytearray()
    while len(chunks) < size:
        piece = sock.recv(size - len(chunks))
        if not piece:
            raise OSError("unexpected EOF reading DNS TCP reply")
        chunks.extend(piece)
    return bytes(chunks)


def probe_dns_once(host="127.0.0.1", port=DEFAULT_DNS_PORT, domain="cloudflare.com", timeout=2.0):
    txid, query = build_dns_query(domain)
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as udp:
            udp.settimeout(timeout)
            udp.sendto(query, (host, port))
            reply, _ = udp.recvfrom(4096)
        if len(reply) >= 12 and not (reply[2] & 0x02):
            return validate_dns_reply(reply, txid)
    except OSError:
        pass
    try:
        with socket.create_connection((host, port), timeout=timeout) as tcp:
            tcp.settimeout(timeout)
            tcp.sendall(struct.pack("!H", len(query)) + query)
            (length,) = struct.unpack("!H", _recv_exact(tcp, 2))
            reply = _recv_exact(tcp, length)
        return validate_dns_reply(reply, txid)
    except OSError:
        return False


def _default_unit_state(unit):
    result = subprocess.run(
        ["systemctl", "show", "--property=ActiveState", "--value", unit],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return result.stdout.strip() or "unknown"


def _default_tunnel_state():
    import ipv6

    return ipv6.tunnel_state()


def reconcile(
    root=ROOT,
    *,
    tailscale=None,
    tailscale_interface=None,
    dns_port=None,
    underlay_path=UNDERLAY_STATE,
    require_protect=False,
    timeout=PROBE_TIMEOUT,
    poll_interval=0.25,
    nft="nft",
    runner=None,
    unit_state_fn=None,
    tunnel_state_fn=None,
    probe_fn=None,
):
    root = Path(root)
    ts_enabled, ts_interface, resolved_port = _resolve_options(tailscale, tailscale_interface, dns_port)
    unit_state_fn = unit_state_fn or _default_unit_state
    tunnel_state_fn = tunnel_state_fn or _default_tunnel_state
    probe_fn = probe_fn or (lambda domain, per_try: probe_dns_once("127.0.0.1", resolved_port, domain, timeout=per_try))

    ipv6_state = policy_state.read(root / "ipv6-state.json")
    if not require_protect and isinstance(ipv6_state, dict) and ipv6_state.get("phase") == "applying":
        return current_mode(root)

    def lock():
        apply(root, "lock", tailscale=ts_enabled, tailscale_interface=ts_interface, nft=nft, runner=runner)
        return "lock"

    if not policy_state.connected(root):
        lock()
        if require_protect:
            raise RuntimeError("connection intent is disconnected")
        return "lock"

    if not require_protect:
        if policy_state.read(underlay_path) is None or not (root / "current/provider.json").is_file():
            return lock()

    deadline = time.monotonic() + max(0.0, timeout)
    last_reason = "readiness deadline reached"
    while True:
        states = {unit: unit_state_fn(unit) for unit in CRITICAL_UNITS}
        if not require_protect and any(
            state not in {"active", "activating", "reloading", "deactivating"} for state in states.values()
        ):
            return lock()
        inactive = [unit for unit, state in states.items() if state != "active"]
        if inactive:
            last_reason = "inactive units: " + ", ".join(f"{u}={states[u]}" for u in inactive)
        else:
            tunnel = tunnel_state_fn()
            if tunnel != "connected":
                last_reason = f"Mullvad tunnel is {tunnel}"
            else:
                for domain in PROBE_DOMAINS:
                    remaining = deadline - time.monotonic()
                    per_try = min(2.0, max(0.1, remaining if remaining > 0 else 0.2))
                    if probe_fn(domain, per_try):
                        if policy_state.connected(root) and all(unit_state_fn(u) == "active" for u in CRITICAL_UNITS):
                            apply(
                                root,
                                "protect",
                                tailscale=ts_enabled,
                                tailscale_interface=ts_interface,
                                nft=nft,
                                runner=runner,
                            )
                            return "protect"
                last_reason = f"DNS probe failed on 127.0.0.1:{resolved_port}"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))

    lock()
    if require_protect:
        raise RuntimeError(f"protected network readiness check failed ({last_reason})")
    return "lock"


def reconcile_if_managed(root, **kwargs):
    if not managed_root(root):
        return None
    return reconcile(root, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["apply", "downgrade-lock", "reconcile"])
    parser.add_argument("mode", nargs="?", choices=MODES)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--nft", default="nft")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.exit(1, "boot-veto requires root\n")
    if args.action == "apply":
        if args.mode is None:
            parser.error("apply requires a mode")
        apply(args.root, args.mode, nft=args.nft)
    elif args.action == "downgrade-lock":
        downgrade_from_protect(args.root, nft=args.nft)
    else:
        reconcile(args.root, nft=args.nft)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
