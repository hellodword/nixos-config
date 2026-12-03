"""Coordinate the declared address family and boot-local overrides."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import policy_state
import underlay

ROOT = Path("/run/site-network-policy")
SYSCTL = Path("/proc/sys/net/ipv6/conf")
TABLE = "site_ipv6_mode"
CONFIG = Path("/etc/site-network/ipv6.json")


def configuration():
    return json.loads(CONFIG.read_text()) if CONFIG.exists() else {"enable": True}


def error_summary(error):
    if isinstance(error, subprocess.SubprocessError):
        command = error.cmd if isinstance(error.cmd, (list, tuple)) else [error.cmd]
        label = Path(str(command[0])).name
        units = [str(arg) for arg in command[1:] if str(arg).endswith(".service")]
        if units:
            label += " " + ", ".join(units)
        if isinstance(error, subprocess.TimeoutExpired):
            return f"{label}: timed out after {error.timeout:g}s"
        return f"{label}: exit {error.returncode}"
    return str(error)


def record_failure(root, phase, error):
    """Keep command diagnostics root-only, with a concise status summary."""
    details = []
    cause = error
    while cause is not None:
        details.extend([str(cause), *getattr(cause, "__notes__", [])])
        for name in ("stdout", "stderr"):
            value = getattr(cause, name, None)
            if value:
                details.append(value.decode(errors="replace") if isinstance(value, bytes) else value)
        cause = cause.__cause__
    for name, data in (
        ("last-error.log", "\n".join(details)[-1024 * 1024:]),
        ("last-error.json", json.dumps({"time": int(time.time()), "phase": phase,
                                       "summary": error_summary(error)})),
    ):
        fd = os.open(root / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(data + "\n")


def run(*args, check=True, data=None, timeout=90):
    return subprocess.run(args, input=data, text=True, capture_output=True, check=check, timeout=timeout)


def state(root=ROOT):
    return policy_state.read(root / "ipv6-state.json")


def ipv4_only(root=ROOT):
    current = state(root)
    return current["ipv4_only"] if current else not configuration()["enable"]


def active(unit):
    return run("systemctl", "is-active", "--quiet", unit, check=False).returncode == 0


def parse_tunnel_json(output):
    text = output.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            parsed, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "state" in parsed:
            return parsed
    return None


def tunnel_state(timeout=5):
    try:
        result = run("mullvad", "status", "--json", check=False, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return "unavailable"
    parsed = parse_tunnel_json(result.stdout)
    return parsed.get("state", "unknown") if parsed else "unavailable"


def wait_tunnel():
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if tunnel_state(timeout=min(5, max(0.01, deadline - time.monotonic()))) == "connected":
            return
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    raise RuntimeError("the local Mullvad tunnel did not become ready")


def tailscale_status(timeout=5):
    try:
        result = run("tailscale", "status", "--json", check=False, timeout=timeout)
        status = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return status if isinstance(status, dict) else None


def tailscale_routed(ipv6=False, timeout=5):
    try:
        result = run("ip", "-6" if ipv6 else "-4", "route", "show", "table", "52", check=False, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(result.stdout.strip())


def wait_tailscale(only4):
    deadline = time.monotonic() + 30

    def remaining(limit):
        return min(limit, max(0, deadline - time.monotonic()))

    while time.monotonic() < deadline:
        status = tailscale_status(timeout=remaining(5))
        if status and status.get("BackendState") == "Running" and tailscale_routed(False, timeout=remaining(5)):
            needs_ipv6 = not only4 and any(":" in ip for ip in status.get("TailscaleIPs") or [])
            if not needs_ipv6 or tailscale_routed(True, timeout=remaining(5)):
                return
        time.sleep(remaining(0.25))
    raise RuntimeError("Tailscale did not finish reconnecting")


def guard(enable, *, allow_loopback=False):
    commands = []
    for family in ("inet", "bridge"):
        if run("nft", "list", "table", family, TABLE, check=False).returncode == 0:
            commands.append(f"delete table {family} {TABLE}")
        if enable:
            chains = ("input", "output", "forward") if family == "inet" else ("forward",)
            match = "meta nfproto ipv6" if family == "inet" else "ether type ip6"
            commands.append(f"table {family} {TABLE} {{")
            for chain in chains:
                loopback = ""
                if allow_loopback and family == "inet" and chain in {"input", "output"}:
                    interface = "iifname" if chain == "input" else "oifname"
                    loopback = f'{interface} "lo" ip6 saddr ::1 ip6 daddr ::1 accept; '
                commands.append(
                    f"chain {chain} {{ type filter hook {chain} priority -310; policy accept; "
                    f"{loopback}{match} counter drop; }}"
                )
            commands.append("}")
    if commands:
        run("nft", "-f", "-", data="\n".join(commands) + "\n")


def devices():
    if not active("NetworkManager.service"):
        return []
    output = run("nmcli", "-t", "-f", "DEVICE,STATE", "device", "status").stdout
    return [line.split(":", 1)[0] for line in output.splitlines() if line.split(":", 1)[-1] == "connected"]


def interfaces(only4):
    if only4:
        for name in devices():
            # Device.modify changes the applied connection, leaving its profile
            # and credentials intact. Native Reapply restores that profile.
            # Some device types are externally managed (Docker/Tailscale) or
            # may disconnect while scanning.
            shown = run("nmcli", "-g", "GENERAL.CON-UUID", "device", "show", name, check=False)
            if shown.returncode != 0:
                continue
            connection = shown.stdout.strip()
            if connection and connection != "--":
                modified = run("nmcli", "device", "modify", name, "ipv6.method", "disabled",
                               "ipv6.addresses", "", "ipv6.gateway", "", "ipv6.routes", "", "ipv6.dns", "",
                               check=False)
                if modified.returncode != 0 and name in devices():
                    modified.check_returncode()
        (SYSCTL / "default/disable_ipv6").write_text("1\n")
        (SYSCTL / "all/disable_ipv6").write_text("1\n")
    else:
        (SYSCTL / "all/disable_ipv6").write_text("0\n")
        for path in SYSCTL.glob("*/disable_ipv6"):
            if path.parent.name == "all":
                continue
            try:
                path.write_text("0\n")
            except OSError:
                continue
        if address := configuration().get("dnsIngress"):
            run("ip", "-6", "address", "replace", address + "/128", "dev", "lo", "nodad")
        for name in devices():
            reapplied = run("nmcli", "device", "reapply", name, check=False)
            if reapplied.returncode != 0 and name in devices():
                reapplied.check_returncode()
        if active("systemd-networkd.service"):
            run("networkctl", "reconfigure", "*")
        elif not active("NetworkManager.service"):
            run("systemctl", "try-restart", "network-addresses-*.service")


def initialize(root=ROOT):
    current = state(root) or {"override": None, "ipv4_only": not configuration()["enable"], "phase": "ready"}
    policy_state.save(root / "ipv6-state.json", current)
    guard(current["ipv4_only"])
    if current["ipv4_only"]:
        interfaces(True)
    elif address := configuration().get("dnsIngress"):
        run("ip", "-6", "address", "replace", address + "/128", "dev", "lo", "nodad")


def reconcile(root=ROOT):
    current = state(root)
    if current and current["ipv4_only"]:
        guard(True)
        interfaces(True)


def wait_dad(timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = run("ip", "-6", "-j", "address", "show", check=False, timeout=max(0.1, deadline - time.monotonic()))
        if result.returncode != 0:
            return
        try:
            entries = json.loads(result.stdout)
        except ValueError:
            return
        tentative = any(
            addr.get("scope") == "global" and addr.get("tentative")
            for entry in entries
            if (Path("/sys/class/net") / entry["ifname"] / "device").exists()
            for addr in entry.get("addr_info", [])
        )
        if not tentative:
            return
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))


def configure_family(only4):
    interfaces(only4)
    if not only4:
        wait_dad()
    policy_state.save(underlay.STATE, underlay.observe(only4))
    run("systemctl", "restart", "site-network-routing.service")


def transition(root, only4, disconnect, apply_policy, tailscale=False):
    """Keep external IPv6 blocked until interfaces and consumers agree."""
    previous = state(root)
    previous_only4 = ipv4_only(root)
    current = {"override": not only4, "ipv4_only": only4, "phase": "applying"}
    tail_active = tailscale and active("tailscaled.service")
    tail_running = False
    if tail_active:
        status = tailscale_status()
        tail_running = (status is not None and status.get("BackendState") == "Running") or tailscale_routed(False)
    guard(True, allow_loopback=not only4)
    policy_state.save(root / "ipv6-state.json", current)
    step = "stopping network services"
    try:
        disconnect()
        if tail_active:
            run("systemctl", "stop", "tailscaled.service")
        step = "applying interface settings"
        configure_family(only4)
        step = "activating DNS and proxy configuration"
        online = apply_policy()
        if not only4:
            guard(False)
        if tail_active:
            run("systemctl", "start", "tailscaled.service")
        if active("systemd-resolved.service"):
            run("resolvectl", "flush-caches")
        if only4:
            interfaces(True)
        step = "waiting for the local tunnel"
        if online:
            wait_tunnel()
            if tail_running:
                step = "waiting for Tailscale"
                wait_tailscale(only4)
        current["phase"] = "ready"
        policy_state.save(root / "ipv6-state.json", current)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        # Restore the interface family needed by the previous generation's
        # listeners. Keep the external packet guard until a successful retry.
        current = dict(previous or {"override": None}, ipv4_only=previous_only4,
                       phase="incomplete", failed_step=step)
        policy_state.save(root / "ipv6-state.json", current)
        try:
            guard(True, allow_loopback=not previous_only4)
            configure_family(previous_only4)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as recovery:
            error.add_note("Restoring guarded interfaces: " + error_summary(recovery))
        raise RuntimeError(
            f"IPv6 transition incomplete after {step}: {error_summary(error)}; "
            "inspect network-ipv6 status, then retry on or off"
        ) from error
    finally:
        if tail_active and not active("tailscaled.service"):
            primary = sys.exception()
            try:
                run("systemctl", "start", "tailscaled.service")
            except (OSError, subprocess.SubprocessError) as cleanup:
                if primary is None:
                    raise
                primary.add_note("Restarting Tailscale: " + error_summary(cleanup))


def status(root, consumers, tailscale=False):
    current = state(root)
    only4 = ipv4_only(root)
    print("Boot default: " + ("dual stack" if configuration()["enable"] else "IPv4 only"))
    override = current.get("override") if current else None
    print("Temporary override: " + ("none" if override is None else "on" if override else "off"))
    print("Requested: " + ("IPv4 only" if only4 else "dual stack (IPv4 preferred)"))
    print("Transition: " + (current["phase"] if current else "ready"))
    if current and "failed_step" in current:
        print("Failed step: " + current["failed_step"])
    failure = root / "last-error.json"
    if failure.exists():
        last = json.loads(failure.read_text())
        print(f"Last failure ({last['time']}): {last['phase']}: {last['summary']}")
        print("Protected details: " + str(root / "last-error.log"))
    values = {p.parent.name: p.read_text().strip() for p in SYSCTL.glob("*/disable_ipv6")}
    enabled = sorted(name for name, value in values.items() if name not in {"all", "default"} and value != "1")
    print("IPv6-enabled interfaces: " + (", ".join(enabled) or "none"))
    tables = [run("nft", "list", "table", family, TABLE, check=False).returncode == 0 for family in ("inet", "bridge")]
    blocked = all(tables)
    print("IPv6 packet guard: " + ("active" if blocked else "partial" if any(tables) else "inactive"))
    connected = policy_state.connected(root)
    print("Connection intent: " + ("connected" if connected else "disconnected"))
    offline = policy_state.read(underlay.STATE) is None
    if offline:
        print("Physical underlay: offline")
    want_proxy = connected and not offline and (root / "current/provider.json").is_file()
    complete = True
    for unit in consumers:
        actual = run("systemctl", "show", "-p", "ActiveState", "--value", unit).stdout.strip()
        print(f"{unit}: {actual}")
        expected = "inactive" if unit == "sing-box.service" and not want_proxy else "active"
        complete &= actual == expected
    applied = root / "current/ipv6-mode.json"
    actual = json.loads(applied.read_text())["ipv4_only"] if applied.exists() else None
    print("DNS/proxy generation: " + ("IPv4 only" if actual else "normal" if actual is False else "unavailable"))
    complete &= actual == only4
    tunnel = tunnel_state()
    print("Mullvad tunnel: " + tunnel)
    if want_proxy:
        complete &= tunnel == "connected"
    elif not connected:
        complete &= tunnel == "disconnected"
    if tailscale:
        print("Tailscale service: " + ("active" if active("tailscaled.service") else "inactive"))
    if only4:
        complete &= blocked and not enabled and values.get("default") == "1"
    else:
        complete &= not any(tables)
    complete &= current is not None and current["phase"] == "ready"
    return 0 if complete else 1
