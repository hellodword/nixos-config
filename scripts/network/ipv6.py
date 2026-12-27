"""Coordinate the declared address family and boot-local overrides."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import policy_state
import underlay
import boot_veto
from mullvad_contract import CT_MARK_HEX

ROOT = Path("/run/site-network-policy")
SYSCTL = Path("/proc/sys/net/ipv6/conf")
NET = Path("/sys/class/net")
TABLE = "site_ipv6_mode"
CONFIG = Path("/etc/site-network/ipv6.json")
MODE_TEXT = {"on": "dual stack (IPv4 preferred)", "underlay": "Tailscale underlay IPv6 (upper-layer IPv4 only)",
             "off": "IPv4 only"}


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
            os.fchmod(fd, 0o600)
            handle.write(data + "\n")


def run(*args, check=True, data=None, timeout=90):
    return subprocess.run(args, input=data, text=True, capture_output=True, check=check, timeout=timeout)


def state(root=ROOT):
    return policy_state.read(root / "ipv6-state.json")


def record_mode(record):
    if "mode" in record:
        if record["mode"] not in MODE_TEXT:
            raise ValueError("invalid IPv6 mode")
        return record["mode"]
    if "ipv4_only" in record:
        return "off" if record["ipv4_only"] else "on"
    return "on" if record["enable"] else "off"


def mode(root=ROOT):
    return record_mode(state(root) or configuration())


def ipv4_only(root=ROOT):
    return mode(root) != "on"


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


def underlay_guard():
    config = configuration()
    interface = json.dumps(config.get("tailscaleInterface", "tailscale0"))
    ports = ", ".join(map(str, config.get("tailscalePorts", [])))
    udp = f'iifname != {interface} udp dport {{ {ports} }} accept' if ports else ""
    return f"""table inet {TABLE} {{
        chain input {{
            type filter hook input priority -155; policy accept;
            meta nfproto != ipv6 accept
            iifname "lo" ip6 saddr ::1 ip6 daddr ::1 accept
            iifname != {interface} ip6 hoplimit 255 icmpv6 type {{ nd-router-advert, nd-neighbor-solicit, nd-neighbor-advert, nd-redirect }} accept
            iifname != {interface} ip6 saddr fe80::/10 ip6 daddr fe80::/10 udp sport 547 udp dport 546 accept
            {udp}
            iifname != {interface} ct state established,related ct mark {CT_MARK_HEX} accept
            counter drop
        }}
        chain output {{
            type filter hook output priority -155; policy accept;
            meta nfproto != ipv6 accept
            oifname "lo" ip6 saddr ::1 ip6 daddr ::1 accept
            oifname != {interface} ip6 hoplimit 255 icmpv6 type {{ nd-router-solicit, nd-neighbor-solicit, nd-neighbor-advert }} accept
            oifname != {interface} ip6 saddr {{ ::, fe80::/10 }} icmpv6 type {{ mld-listener-query, mld-listener-report, mld-listener-done, mld2-listener-report }} accept
            oifname != {interface} ip6 saddr fe80::/10 ip6 daddr {{ ff02::1:2, ff05::1:3 }} udp sport 546 udp dport 547 accept
            oifname != {interface} meta mark & 0xff0000 == 0x80000 accept
            counter reject
        }}
        chain forward {{
            type filter hook forward priority -155; policy accept;
            meta nfproto ipv6 counter drop
        }}
    }}"""


def guard(target, *, allow_loopback=False):
    commands = []
    for family in ("inet", "bridge"):
        if run("nft", "list", "table", family, TABLE, check=False).returncode == 0:
            commands.append(f"delete table {family} {TABLE}")
    if target != "on":
        commands.append(f"table bridge {TABLE} {{\n"
                        "chain forward { type filter hook forward priority -310; policy accept; ether type ip6 counter drop; }\n}")
    if target == "underlay":
        commands.append(underlay_guard())
    elif target == "off":
        loopback_addrs = ["::1"]
        if allow_loopback and (ingress := configuration().get("dnsIngress")):
            loopback_addrs.append(ingress)
        addr_expr = loopback_addrs[0] if len(loopback_addrs) == 1 else "{ " + ", ".join(loopback_addrs) + " }"
        commands.append(f"table inet {TABLE} {{")
        for chain in ("input", "output", "forward"):
            loopback = ""
            if allow_loopback and chain != "forward":
                interface = "iifname" if chain == "input" else "oifname"
                loopback = f'{interface} "lo" ip6 saddr {addr_expr} ip6 daddr {addr_expr} accept; '
            commands.append(f"chain {chain} {{ type filter hook {chain} priority -310; policy accept; "
                            f"{loopback}meta nfproto ipv6 counter drop; }}")
        commands.append("}")
    if commands:
        run("nft", "-f", "-", data="\n".join(commands) + "\n")


def devices():
    if not active("NetworkManager.service"):
        return []
    output = run("nmcli", "-t", "-f", "DEVICE,STATE", "device", "status").stdout
    return [line.split(":", 1)[0] for line in output.splitlines() if line.split(":", 1)[-1] == "connected"]


def physical(name):
    return (NET / name / "device").exists()


def disable_value(target, name):
    if target == "underlay":
        return "0" if name in {"all", "lo"} or physical(name) else "1"
    return "1" if target == "off" else "0"


def interface_values():
    values = {}
    for path in SYSCTL.glob("*/disable_ipv6"):
        try:
            values[path.parent.name] = path.read_text().strip()
        except FileNotFoundError:
            continue
    return values


def interface_sysctls(target):
    before = interface_values()
    # Writing all also updates default and existing links. Apply exceptions last.
    for name in ("all", "default", *(name for name in before if name not in {"all", "default"})):
        path = SYSCTL / name / "disable_ipv6"
        value = disable_value(target, name)
        try:
            if path.read_text().strip() != value:
                path.write_text(value + "\n")
        except FileNotFoundError:
            if name in {"all", "default", "lo"}:
                raise
    return before


def interfaces(target, *, reconfigure=False):
    connected = devices()
    if target == "off":
        for name in connected:
            # Device.modify applies to this connection for its current lifetime.
            shown = run("nmcli", "-g", "GENERAL.CON-UUID", "device", "show", name, check=False)
            if shown.returncode == 0 and shown.stdout.strip() not in {"", "--"}:
                modified = run("nmcli", "device", "modify", name, "ipv6.method", "disabled",
                               "ipv6.addresses", "", "ipv6.gateway", "", "ipv6.routes", "", "ipv6.dns", "",
                               check=False)
                if modified.returncode != 0 and name in devices():
                    modified.check_returncode()
    before = interface_sysctls(target)
    if target == "off":
        return
    if address := configuration().get("dnsIngress"):
        if target == "underlay":
            run("ip", "-6", "address", "flush", "dev", "lo", "to", address + "/128")
        else:
            run("ip", "-6", "address", "replace", address + "/128", "dev", "lo", "nodad")
    for name in connected:
        if target == "underlay" and not (physical(name) and (reconfigure or before.get(name) == "1")):
            continue
        reapplied = run("nmcli", "device", "reapply", name, check=False)
        if reapplied.returncode != 0 and name in devices():
            reapplied.check_returncode()
    if reconfigure:
        if active("systemd-networkd.service"):
            links = [name for name in before if physical(name)] if target == "underlay" else ["*"]
            if links:
                run("networkctl", "reconfigure", *links)
        elif not active("NetworkManager.service"):
            run("systemctl", "try-restart", "network-addresses-*.service")


def initialize(root=ROOT):
    current = state(root) or {"override": None, "mode": record_mode(configuration()), "phase": "ready"}
    policy_state.save(root / "ipv6-state.json", current)
    target = record_mode(current)
    if target == "on" and current.get("phase", "ready") == "ready":
        guard("on")
        if address := configuration().get("dnsIngress"):
            run("ip", "-6", "address", "replace", address + "/128", "dev", "lo", "nodad")
    else:
        reconcile(root)


def reconcile(root=ROOT):
    current = state(root)
    if current:
        target = record_mode(current)
        if current.get("phase", "ready") != "ready":
            guard("off", allow_loopback=target != "off")
        elif target != "on":
            guard(target)
        if target != "on":
            interfaces(target)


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
            if physical(entry["ifname"])
            for addr in entry.get("addr_info", [])
        )
        if not tentative:
            return
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))


def configure_family(target):
    interfaces(target, reconfigure=True)
    if target != "off":
        wait_dad()
    policy_state.save(underlay.STATE, underlay.observe(target != "on"))
    run("systemctl", "restart", "site-network-routing.service")


def transition(root, target, disconnect, apply_policy, tailscale=False):
    """Keep external IPv6 blocked until interfaces and consumers agree."""
    previous = state(root)
    previous_mode = record_mode(previous or configuration())
    current = {"override": target, "mode": target, "phase": "applying"}
    tail_active = tailscale and active("tailscaled.service")
    tail_running = False
    if tail_active:
        status = tailscale_status()
        tail_running = (status is not None and status.get("BackendState") == "Running") or tailscale_routed(False)
    guard("off", allow_loopback=target != "off")
    boot_veto.sync_if_managed(root, "closed", tailscale=tailscale)
    policy_state.save(root / "ipv6-state.json", current)
    step = "stopping network services"
    try:
        disconnect()
        if tail_active:
            run("systemctl", "stop", "tailscaled.service")
        step = "applying interface settings"
        configure_family(target)
        step = "activating DNS and proxy configuration"
        online = apply_policy()
        if target != "off":
            guard(target)
        boot_veto.sync_if_managed(root, "lock", tailscale=tailscale)
        if tail_active:
            run("systemctl", "start", "tailscaled.service")
        if active("systemd-resolved.service"):
            run("resolvectl", "flush-caches")
        if target != "on":
            interfaces(target)
        step = "waiting for the local tunnel"
        if online:
            wait_tunnel()
            if tail_running:
                step = "waiting for Tailscale"
                wait_tailscale(target != "on")
            step = "verifying protected DNS readiness"
            boot_veto.reconcile_if_managed(root, tailscale=tailscale, underlay_path=underlay.STATE, require_protect=True)
        current["phase"] = "ready"
        policy_state.save(root / "ipv6-state.json", current)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        # The active generation needs its listener addresses throughout rollback.
        current = dict(previous or {"override": None}, mode=previous_mode,
                       phase="incomplete", failed_step=step)
        policy_state.save(root / "ipv6-state.json", current)
        try:
            boot_veto.sync_if_managed(root, "lock", tailscale=tailscale)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as veto_recovery:
            error.add_note("Restoring boot veto lock: " + error_summary(veto_recovery))
        try:
            guard("off", allow_loopback=previous_mode != "off")
            configure_family(previous_mode)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as recovery:
            error.add_note("Restoring guarded interfaces: " + error_summary(recovery))
        raise RuntimeError(
            f"IPv6 transition incomplete at {step}: {error_summary(error)}. "
            "Inspect net ipv6 status, then retry on, underlay or off."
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


def guard_status():
    hooks = {}
    for family in ("inet", "bridge"):
        result = run("nft", "-j", "list", "table", family, TABLE, check=False)
        if result.returncode == 0:
            hooks[family] = {c["hook"]: c["prio"] for item in json.loads(result.stdout)["nftables"]
                             if (c := item.get("chain")) and "hook" in c}
    if not hooks:
        return "inactive"
    if hooks.get("bridge") == {"forward": -310}:
        for priority, label in ((-155, "underlay"), (-310, "active")):
            if hooks.get("inet") == dict.fromkeys(("input", "output", "forward"), priority):
                return label
    return "partial"


def status(root, consumers, tailscale=False):
    current = state(root)
    default = record_mode(configuration())
    target = record_mode(current) if current else default
    print("Boot default: " + MODE_TEXT[default])
    override = current.get("override") if current else None
    print("Temporary override: " + ("none" if override is None else target))
    print("Requested: " + MODE_TEXT[target])
    phase = (current or {}).get("phase", "ready")
    print("Transition: " + phase)
    if current and "failed_step" in current:
        print("Failed step: " + current["failed_step"])
    failure = root / "last-error.json"
    if failure.exists():
        last = json.loads(failure.read_text())
        print(f"Last failure ({last['time']}): {last['phase']}: {last['summary']}")
        print("Protected details: " + str(root / "last-error.log"))
    values = interface_values()
    enabled = sorted(name for name, value in values.items() if name not in {"all", "default"} and value != "1")
    print("IPv6-enabled interfaces: " + (", ".join(enabled) or "none"))
    packet_guard = guard_status()
    print("IPv6 packet guard: " + packet_guard)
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
    complete &= actual == (target != "on")
    tunnel = tunnel_state()
    print("Mullvad tunnel: " + tunnel)
    if want_proxy:
        complete &= tunnel == "connected"
    elif not connected:
        complete &= tunnel == "disconnected"
    if tailscale:
        print("Tailscale service: " + ("active" if active("tailscaled.service") else "inactive"))
    complete &= packet_guard == {"on": "inactive", "underlay": "underlay", "off": "active"}[target]
    required = {"all", "default", "lo"}
    required.update(name for name in values if target != "on" or physical(name))
    complete &= all(values.get(name) == disable_value(target, name) for name in required)
    complete &= current is not None and phase == "ready"
    return 0 if complete else 1
