#!/usr/bin/env python3
"""Keyless early-boot nftables veto state machine and protected readiness probe."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time

import policy_state

TABLE = "site_boot_veto"
ROOT = Path("/run/site-network-policy")
CONFIG = Path("/etc/site-network/ipv6.json")
VETO_DIR = Path("/etc/site-network/veto")
UNDERLAY_STATE = Path("/run/site-network-underlay/underlay.json")
MODES = ("closed", "lock", "protect")
CRITICAL_UNITS = ("mullvad-daemon.service", "site-dns.service", "sing-box.service")
PROBE_DOMAINS = ("cloudflare.com", "doh.pub")
DEFAULT_DNS_PORT = 5300
PROBE_TIMEOUT = 45.0


def host_dns_port(config_path=CONFIG):
    return int(json.loads(config_path.read_text(encoding="utf-8")).get("dnsPort", DEFAULT_DNS_PORT)) if config_path.exists() else DEFAULT_DNS_PORT


def managed_root(root):
    return Path(root) == ROOT or (Path(root) / "veto-state.json").exists()


def current_mode(root=ROOT):
    record = policy_state.read(Path(root) / "veto-state.json")
    return record["mode"] if isinstance(record, dict) and record.get("mode") in MODES else "closed"


def refresh_status(root):
    if managed_root(root):
        import public_status
        public_status.refresh(root)


def _apply_locked(root, mode, *, rules_dir=None, nft="nft", runner=None):
    if mode not in MODES:
        raise ValueError(f"invalid boot veto mode: {mode}")
    nft_path = Path(root) / "veto-state.nft"
    ruleset = (Path(rules_dir or VETO_DIR) / f"{mode}.nft").read_text(encoding="utf-8")
    previous = nft_path.read_bytes() if not nft_path.is_symlink() and nft_path.is_file() else None
    policy_state.save_bytes(nft_path, ruleset.encode())
    try:
        runner("-f", "-", data=ruleset) if runner is not None else subprocess.run([nft, "-f", str(nft_path)], check=True, capture_output=True, text=True, timeout=30)
    except Exception:
        nft_path.unlink(missing_ok=True) if previous is None else policy_state.save_bytes(nft_path, previous)
        raise
    policy_state.save(Path(root) / "veto-state.json", {"mode": mode})
    return ruleset


def apply(root, mode, *, rules_dir=None, nft="nft", runner=None):
    root = Path(root)
    with policy_state.locked(root / ".veto.lock"):
        ruleset = _apply_locked(root, mode, rules_dir=rules_dir, nft=nft, runner=runner)
    refresh_status(root)
    return ruleset


def downgrade_from_protect(root=ROOT, *, rules_dir=None, nft="nft", runner=None):
    root = Path(root)
    if not root.exists():
        return False
    with policy_state.locked(root / ".veto.lock"):
        if current_mode(root) != "protect":
            return False
        _apply_locked(root, "lock", rules_dir=rules_dir, nft=nft, runner=runner)
    refresh_status(root)
    return True


def restore(root=ROOT, *, nft="nft", runner=None):
    root, nft_path = Path(root), Path(root) / "veto-state.nft"
    if not root.is_symlink() and root.is_dir():
        with policy_state.locked(root / ".veto.lock"):
            if not root.is_symlink() and root.is_dir() and not nft_path.is_symlink() and nft_path.is_file():
                runner("-f", "-", data=nft_path.read_text(encoding="utf-8")) if runner is not None else subprocess.run([nft, "-f", str(nft_path)], check=True, capture_output=True, text=True, timeout=30)
                return True
    return False


def sync_if_managed(root, mode, *, rules_dir=None, nft="nft", runner=None):
    return apply(root, mode, rules_dir=rules_dir, nft=nft, runner=runner) if managed_root(root) else None


def probe_dns_once(host="127.0.0.1", port=DEFAULT_DNS_PORT, domain="cloudflare.com", timeout=2.0):
    from dns import exception, message, query, rcode, rdatatype
    try:
        q = message.make_query(domain.rstrip(".") + ".", "A")
        reply, _ = query.udp_with_fallback(q, host, port=port, timeout=timeout)
    except (OSError, EOFError, ValueError, exception.DNSException):
        return False
    return reply.rcode() == rcode.NOERROR and any(
        rr.rdtype == rdatatype.A and any(hasattr(r, "address") for r in rr) for rr in reply.answer
    )


def reconcile(root=ROOT, *, rules_dir=None, dns_port=None, underlay_path=UNDERLAY_STATE, require_protect=False,
              timeout=PROBE_TIMEOUT, poll_interval=0.25, nft="nft", runner=None,
              unit_state_fn=None, tunnel_state_fn=None, probe_fn=None):
    root = Path(root)
    resolved_port = host_dns_port() if dns_port is None else int(dns_port)
    if unit_state_fn is None:
        unit_state_fn = lambda u: subprocess.run(  # noqa: E731
            ["systemctl", "show", "--property=ActiveState", "--value", u],
            check=False, capture_output=True, text=True, timeout=5,
        ).stdout.strip() or "unknown"
    if tunnel_state_fn is None:
        import ipv6
        tunnel_state_fn = ipv6.tunnel_state
    probe_fn = probe_fn or (lambda domain, dt: probe_dns_once("127.0.0.1", resolved_port, domain, timeout=dt))
    ipv6_state = policy_state.read(root / "ipv6-state.json")
    if not require_protect and isinstance(ipv6_state, dict) and ipv6_state.get("phase") == "applying":
        return current_mode(root)

    def lock():
        apply(root, "lock", rules_dir=rules_dir, nft=nft, runner=runner)
        return "lock"

    deadline, last_reason = time.monotonic() + max(0.0, timeout), "readiness deadline reached"
    if not require_protect and policy_state.connected(root) and (policy_state.read(underlay_path) is None or not (root / "current/provider.json").is_file()):
        return lock()
    while True:
        if not policy_state.connected(root):
            last_reason = "connection intent is disconnected"
            break
        states = {u: unit_state_fn(u) for u in CRITICAL_UNITS}
        if not require_protect and any(s not in {"active", "activating", "reloading", "deactivating"} for s in states.values()):
            return lock()
        if inactive := [u for u, s in states.items() if s != "active"]:
            last_reason = "inactive units: " + ", ".join(f"{u}={states[u]}" for u in inactive)
        elif (tunnel := tunnel_state_fn()) != "connected":
            last_reason = f"Mullvad tunnel is {tunnel}"
        else:
            for domain in PROBE_DOMAINS:
                rem = deadline - time.monotonic()
                if probe_fn(domain, min(2.0, max(0.1, rem if rem > 0 else 0.2))):
                    with policy_state.locked(root / ".veto.lock"):
                        if ok := (policy_state.connected(root) and all(unit_state_fn(u) == "active" for u in CRITICAL_UNITS)):
                            _apply_locked(root, "protect", rules_dir=rules_dir, nft=nft, runner=runner)
                    if ok:
                        refresh_status(root)
                        return "protect"
                    break
            last_reason = f"DNS probe failed on 127.0.0.1:{resolved_port}"
        if (rem := deadline - time.monotonic()) <= 0:
            break
        time.sleep(min(poll_interval, rem))
    lock()
    if require_protect:
        raise RuntimeError(f"protected network readiness check failed ({last_reason})")
    return "lock"


def reconcile_if_managed(root, **kwargs):
    return reconcile(root, **kwargs) if managed_root(root) else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["apply", "downgrade-lock", "reconcile", "restore"])
    parser.add_argument("mode", nargs="?", choices=MODES)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--nft", default="nft")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.exit(1, "boot-veto requires root\n")
    if args.action == "apply":
        apply(args.root, args.mode, nft=args.nft) if args.mode else parser.error("apply requires a mode")
    else:
        {"downgrade-lock": downgrade_from_protect, "restore": restore, "reconcile": reconcile}[args.action](args.root, nft=args.nft)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
