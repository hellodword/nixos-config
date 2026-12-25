#!/usr/bin/env python3
"""Publish physical default-route bindings for the network policy coordinator."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import time
import policy_state


STATE = Path("/run/site-network-underlay/underlay.json")
LOCK = Path("/run/site-network-policy/.lock")


def select(routes, links, addresses, physical, family=None):
    usable = {link["ifname"] for link in links if link["ifname"] in physical
              and "UP" in link.get("flags", []) and link.get("operstate") in ("UP", "UNKNOWN")}
    bindings = {device: {} for device in usable}
    for entry in addresses:
        device = entry["ifname"]
        if device not in usable:
            continue
        for address in entry.get("addr_info", []):
            flags = address.get("flags", [])
            if address.get("scope") != "global" or any(address.get(f) or f in flags
                                                      for f in ("tentative", "deprecated", "dadfailed")):
                continue
            value = ipaddress.ip_address(address["local"])
            if value.is_loopback or value.is_link_local or value.is_unspecified or value.is_multicast:
                continue
            candidate = (bool(address.get("temporary") or "temporary" in flags), value)
            previous = bindings[device].get(value.version)
            if previous is None or candidate < previous:
                bindings[device][value.version] = candidate

    eligible = []
    for route in routes:
        device = route.get("dev")
        if route.get("dst") != "default" or route.get("type", "unicast") != "unicast" or not bindings.get(device):
            continue
        version = family
        if version is None and route.get("gateway"):
            version = ipaddress.ip_address(route["gateway"]).version
        if version is None or version in bindings[device]:
            eligible.append(route)
    if not eligible:
        return None
    route = min(eligible, key=lambda r: (r.get("metric", 0), r["dev"]))
    device = route["dev"]
    return {"interface": device, "gateway": route.get("gateway"),
            **{f"ipv{v}": str(value) for v, (_, value) in bindings[device].items()}}


def observe(ipv4_only=None, timeout=10):
    if ipv4_only is None:
        import ipv6
        ipv4_only = ipv6.ipv4_only()
    deadline = time.monotonic() + timeout
    def ip(*args):
        return json.loads(subprocess.run(["ip", "-j", *args], check=True, capture_output=True,
                                         text=True, timeout=max(0.001, deadline - time.monotonic())).stdout)
    links = ip("link", "show")
    physical = {link["ifname"] for link in links if (Path("/sys/class/net") / link["ifname"] / "device").exists()}
    # Mullvad policy tables are deliberately not candidates. Prefer an IPv4
    # default when present, otherwise use the IPv6 physical default.
    addresses = ip("address", "show")
    selected = select(ip("-4", "route", "show", "table", "main"), links, addresses, physical, 4)
    if selected is not None:
        if ipv4_only:
            selected.pop("ipv6", None)
        return selected
    if not ipv4_only:
        return select(ip("-6", "route", "show", "table", "main"), links, addresses, physical, 6)
    return None


def notify_ready():
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        channel.connect("\0" + address[1:] if address.startswith("@") else address)
        channel.sendall(b"READY=1")


def drain_events(selector, stream, debounce=0.15, max_wait=0.5):
    started = time.monotonic()
    quiet_until = started + debounce
    max_deadline = started + max_wait
    while True:
        now = time.monotonic()
        timeout = min(quiet_until, max_deadline) - now
        if timeout <= 0:
            return True
        if not selector.select(timeout=timeout):
            return True
        chunk = os.read(stream.fileno(), 65536)
        if not chunk:
            return False
        quiet_until = min(time.monotonic() + debounce, max_deadline)


def watch(output_path, reconcile_command="network-policy", spawn_monitor=None, lock_path=LOCK):
    if spawn_monitor is None:
        def spawn_monitor():
            return subprocess.Popen(
                ["ip", "monitor", "link", "address", "route"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )

    initial = True
    reconcile_pending = True

    def refresh():
        nonlocal initial, reconcile_pending
        with policy_state.locked(lock_path):
            try:
                current = observe()
            except (OSError, ValueError, subprocess.SubprocessError):
                return False
            changed = initial or current != policy_state.read(output_path)
            if not changed and not reconcile_pending:
                return True
            if changed:
                policy_state.save(output_path, current)
                reconcile_pending = True
        if initial:
            notify_ready()
            initial = False
        try:
            subprocess.run([reconcile_command, "reconcile-runtime"], check=True)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Underlay runtime reconciliation failed: {error}", file=sys.stderr, flush=True)
            return False
        reconcile_pending = False
        return True

    running = True

    def handle_stop(_signum, _frame):
        nonlocal running
        running = False

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, handle_stop)

    while running:
        monitor = spawn_monitor()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(monitor.stdout, selectors.EVENT_READ)
                retry_at = None if refresh() else time.monotonic() + 1.0
                while running:
                    timeout = 1.0 if retry_at is None else max(0, retry_at - time.monotonic())
                    if selector.select(timeout=timeout):
                        if not os.read(monitor.stdout.fileno(), 65536) or not drain_events(selector, monitor.stdout):
                            break
                        if retry_at is not None and time.monotonic() < retry_at:
                            continue
                    elif monitor.poll() is not None:
                        break
                    elif retry_at is None:
                        continue
                    retry_at = None if refresh() else time.monotonic() + 1.0
        finally:
            if monitor.poll() is None:
                monitor.terminate()
                try:
                    monitor.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    monitor.kill()
                    monitor.wait()
            if monitor.stdout is not None:
                monitor.stdout.close()
        if running:
            time.sleep(0.5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=STATE)
    parser.add_argument("--lock", type=Path, default=LOCK)
    parser.add_argument("--reconcile-command", default="network-policy")
    args = parser.parse_args()
    watch(args.output, args.reconcile_command, lock_path=args.lock)


if __name__ == "__main__":
    main()
