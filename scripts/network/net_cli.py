"""Unified operator control plane for network protection, encrypted DNS, and split routing."""
import os
import sys

PUBLIC_STATUS = "/run/site-network-policy/public-status.json"
SUDO = "/run/wrappers/bin/sudo"
DAEMON_LOG = "/var/log/mullvad-vpn/daemon.log"
LOG_UNITS = {
    "dns": ("site-dns", "site-network-exclude-dns"),
    "proxy": ("sing-box",),
    "tunnel": ("mullvad-daemon", "site-network-connect", "site-network-routing",
               "site-network-underlay", "site-container-network"),
}


def read_json(path):
    import json
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def badge(data):
    gate = data["gate"]
    if gate == "closed":
        return " Closed", "critical"
    if not data.get("issue") and gate == data["intent"]:
        if gate == "protect":
            delay = data.get("purposes", {}).get("proxy", {}).get("latency_ms")
            return " Protect" + (f" · {delay}ms" if type(delay) is int else ""), "protected"
        if gate == "lock":
            return " Lock", "locked"
    return f" {gate.capitalize()} !", "degraded"


def purpose_line(name, info, detail=False):
    active = info.get("active") or "—"
    delay = info.get("latency_ms")
    latency = f" · {delay}ms" if type(delay) is int else ""
    target = info.get("target")
    alias = f" → {target}" if target and name != target else ""
    choice = f"  pinned={info.get('pinned') or '—'}" if info.get("pinned") or detail else ""
    if detail:
        choice += "  exits=" + (", ".join(info["exits"]) or "—")
    return f"{name}{alias}  {active}{latency}{choice}"


def human_status(data, color=False):
    _, state = badge(data)
    gate = data["gate"].capitalize()
    if color:
        code = {"protected": 32, "locked": 33, "critical": 31, "degraded": 31}[state]
        gate = f"\033[1;{code}m{gate}\033[0m"
    link = data.get("underlay") or {}
    addresses = "  ".join(f"{key}={link[key]}" for key in ("gateway", "ipv4", "ipv6") if link.get(key))
    family = data["ipv6"]
    services = data["services"]
    expected = " (expected inactive)" if not services["sing_box_expected"] else ""
    rows = [
        ("Gate", f"{gate}  intent={data['intent']}  generation={data.get('generation') or '—'}"),
        ("Underlay", f"{link.get('interface', 'offline')}  {addresses}".rstrip()),
        ("IPv6", f"{family['label']}  guard={family['guard']}  {family['phase']}"),
        ("Services", f"site-dns={services['site_dns']}  sing-box={services['sing_box']}{expected}  "
                     f"Mullvad={services['mullvad']}  tailscaled={services['tailscale']}"),
    ]
    for i, (name, info) in enumerate(data.get("purposes", {}).items()):
        rows.append(("Purposes" if not i else "", purpose_line(name, info)))
    rows.extend([("Issue", data.get("issue") or "none"), ("Action", data.get("suggested_action") or "—")])
    return "\n".join(f"{key:<10}{value}" for key, value in rows)


def _escape_html(text):
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#x27;")
    )


def status(flags):
    with open(PUBLIC_STATUS, encoding="utf-8") as handle:
        raw = handle.read()
    if flags == ["--json"]:
        sys.stdout.write(raw)
        return 0
    import json
    data = json.loads(raw)
    if flags == ["--waybar"]:
        text, style = badge(data)
        print(json.dumps({"text": text, "class": style, "tooltip": _escape_html(human_status(data))},
                         ensure_ascii=False))
    else:
        print(human_status(data, sys.stdout.isatty() and "NO_COLOR" not in os.environ))
    return 0


def parse(argv):
    import argparse
    import math

    parser = argparse.ArgumentParser(
        prog="net",
        description=__doc__,
        epilog="Run `net` with no arguments for an instant unprivileged status overview.",
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, help_text):
        return commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)

    status_cmd = command("status", "Show gate, underlay, IPv6, service, and purpose status without sudo")
    formats = status_cmd.add_mutually_exclusive_group()
    formats.add_argument("--json", action="store_true", help="Emit the raw public-status.json payload")
    formats.add_argument("--waybar", action="store_true", help="Emit Waybar custom-module JSON")
    command("protect", "Enable protected egress and verify tunnel, DNS, and proxy readiness")
    command("lock", "Block ordinary WAN egress while keeping Tailnet and `net direct` available")
    command("direct", "Run a command or shell on native physical egress, or manage direct DNS")
    trace = command("trace", "Trace matched policy rules and compare :5302 FakeIP vs :5300 real DNS")
    trace.add_argument("--connect", action="store_true", help="Test live SOCKS5h/TLS handshake via :10800")
    trace.add_argument("target", metavar="DOMAIN|IP|URL", help="Target domain, IP, host:port, or URL")
    watch = command("watch", "Stream active connections, matched rules, outbound chains, and transfer rates")
    watch.add_argument("filter", nargs="?", default="", metavar="FILTER", help="Case-insensitive substring filter")
    watch.add_argument("--once", action="store_true", help="Print a single snapshot and exit")
    watch.add_argument("--interval", type=float, default=1, metavar="SEC", help="Refresh interval in seconds (default: 1)")
    exits = command("exit", "Inspect purpose latencies or pin authorized exits in selections.json")
    actions = exits.add_subparsers(dest="action", metavar="ACTION")
    actions.add_parser("status", help="Show authorized exits, pins, active nodes, and latencies")
    pin = actions.add_parser("set", help="Pin a purpose group to an authorized exit and hot-apply")
    pin.add_argument("purpose", metavar="PURPOSE")
    pin.add_argument("exit", metavar="EXIT")
    actions.add_parser("reset", help="Clear a pinned exit (`all` clears every pin) and hot-apply").add_argument(
        "purpose", metavar="PURPOSE|all"
    )
    command("dns", "Inspect per-group DoH/DoT health and cache hit rates, or flush local caches").add_argument(
        "action", choices=["status", "flush"], nargs="?", default="status"
    )
    command("check", "Validate candidate fragments and provider configuration in an offline sandbox")
    command("apply", "Validate and atomically activate candidate policy with automatic rollback")
    command("ipv6", "Inspect or atomically switch the runtime IPv6 mode (`on`, `underlay`, `off`)").add_argument(
        "action", choices=["status", "on", "underlay", "off"], nargs="?", default="status"
    )
    logs = command("logs", "Aggregate journald and Mullvad daemon logs by subsystem")
    logs.add_argument("group", choices=["all", *LOG_UNITS], nargs="?", default="all")
    logs.add_argument("-f", "--follow", action="store_true", help="Follow live log output")
    logs.add_argument("-n", "--lines", type=int, default=80, metavar="N", help="Number of recent lines (default: 80)")
    args = parser.parse_args(argv)
    if args.command == "watch" and (not math.isfinite(args.interval) or args.interval <= 0):
        watch.error("--interval must be a positive number of seconds")
    if args.command == "logs" and args.lines < 0:
        logs.error("--lines must be nonnegative")
    if args.command == "trace":
        from net_trace import parse_target
        try:
            args.target = parse_target(args.target)
        except ValueError as error:
            trace.error(str(error))
    return args


def elevate(argv, self_bin):
    import subprocess
    options = []
    if not sys.stdin.isatty():
        try:
            if subprocess.run([SUDO, "-n", "true"], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode:
                raise PermissionError
        except OSError:
            raise RuntimeError("root privileges required (run in an interactive terminal or via sudo)") from None
        options = ["-n"]
    os.execv(SUDO, ["sudo", *options, "--", self_bin, *argv])


def lockdown(command, config, root):
    import subprocess
    import boot_veto
    mode = "connect" if command == "protect" else "disconnect"
    subprocess.run([config["runtimeCommand"], "lockdown", mode], check=True)
    data = read_json(root / "public-status.json")
    if boot_veto.current_mode(root) != command or data["gate"] != command or data["intent"] != command:
        raise RuntimeError(data.get("issue") or f"gate is {data['gate']}, expected {command}")
    print(f"Gate  {command.capitalize()}  Mullvad={data['services']['mullvad']}")
    return 0


def connection_table(connections, pattern, previous, elapsed):
    fields = ["HOST", "DESTINATION", "RULE", "CHAINS", "↑ B/s", "↓ B/s"]
    rows, totals = [], {}
    for item in connections:
        meta = item["metadata"]
        address = meta.get("destinationIP", "")
        if ":" in address:
            address = f"[{address}]"
        dest = address + ":" + str(meta.get("destinationPort", ""))
        rule = " ".join(filter(None, [item.get("rule"), item.get("rulePayload")]))
        row = [meta.get("host") or "—", dest, rule, " → ".join(item.get("chains") or [])]
        if pattern.casefold() not in " ".join(row).casefold():
            continue
        key = item["id"]
        totals[key] = (item["upload"], item["download"])
        before = previous.get(key, totals[key])
        rates = [str(round(max(0, count - last) / elapsed)) for count, last in zip(totals[key], before)]
        rows.append(["".join(c for c in value if c.isprintable()) for value in row] + rates)
    widths = [max(map(len, column)) for column in zip(fields, *rows)]
    lines = ["  ".join(cell.ljust(size) for cell, size in zip(row, widths)).rstrip() for row in [fields, *rows]]
    return "\n".join(lines), totals


def watch(args, root, port):
    import signal
    import time
    import public_status

    once = args.once or not sys.stdout.isatty()
    previous, last = {}, time.monotonic()

    def stop(_sig, _frame):
        raise KeyboardInterrupt

    handlers = {} if once else {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        while True:
            items = public_status.clash(root, port, "/connections").get("connections") or []
            now = time.monotonic()
            table, previous = connection_table(items, args.filter, previous, max(now - last, 1e-6))
            last = now
            print(("" if once else "\033[H\033[2J") + table, flush=True)
            if once:
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def exits(args, config, root):
    import json
    from pathlib import Path
    import subprocess
    import domain_policy
    import policy_state
    import public_status

    path = Path(config["selections"])
    with policy_state.locked(root / ".selections.lock"):
        bindings = public_status.metadata(root)
        old = path.read_bytes() if path.exists() else None
        try:
            pins = json.loads(old) if old is not None else {}
        except json.JSONDecodeError:
            pins = domain_policy.read_json(path, read_json(config["policy"])["jsoncTool"])
        if not isinstance(pins, dict):
            raise ValueError("expected a purpose to exit mapping in selections.json")
        targets = {name: info["target"] for name, info in bindings.items()}
        if args.action in (None, "status"):
            nodes = public_status.proxies(root, config["clash_port"])
            overrides = {targets.get(name, name): choice for name, choice in pins.items()}
            for name, info in bindings.items():
                active, delay = public_status.selection(nodes, info["target"])
                print(purpose_line(name, info | {"active": active, "latency_ms": delay,
                                                "pinned": overrides.get(info["target"])}, detail=True))
            if not bindings:
                print("No active provider")
            return 0

        if args.action == "reset" and args.purpose == "all":
            desired = {}
        else:
            if args.purpose not in bindings:
                print(f"net exit: unknown purpose {args.purpose}", file=sys.stderr)
                return 2
            target = targets[args.purpose]
            desired = {name: value for name, value in pins.items() if targets.get(name, name) != target}
            if args.action == "set":
                if args.exit not in bindings[args.purpose]["exits"]:
                    print(f"net exit: unauthorized exit for {args.purpose}", file=sys.stderr)
                    return 2
                desired[target] = args.exit
        policy_state.save(path, desired)
        try:
            subprocess.run([config["runtimeCommand"], "apply"], check=True)
        except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
            if old is None:
                path.unlink(missing_ok=True)
            else:
                policy_state.save_bytes(path, old)
            subprocess.run([config["runtimeCommand"], "refresh-status"], check=False)
            raise
        # Successful activation publishes the snapshot before returning.
        print("Exit selections updated")
        return 0


def dns_report(output):
    lines = []
    for line in output.strip().splitlines():
        kind, group, *fields = line.split("|")
        if kind == "SRV":
            name, order, protocol, address, state, queries, drops = fields
            label = {"https": "DoH", "tls": "DoT"}[protocol]
            lines.append(f"SRV   {group:<14} {state:<4} order={order} {label} {address}  "
                         f"queries={queries} drops={drops}  {name}")
        elif kind == "POOL":
            entries, hits, misses, failovers = map(int, fields)
            rate = hits * 100 / (hits + misses) if hits + misses else 0
            lines.append(f"POOL  {group:<14} entries={entries} hit-rate={rate:.1f}% failovers={failovers}")
        else:
            raise ValueError("invalid dnsdist status response")
    if not lines:
        raise ValueError("empty dnsdist status response")
    return "\n".join(lines)


def dns(action, config):
    import subprocess
    import exclude
    expression = "dumpDnsStatus()" if action == "status" else "flushAllCaches()"
    response = subprocess.run([config["dnsdist"], "-C", config["dnsClient"], "-c", "-e", expression],
                              check=True, capture_output=True, text=True, timeout=5).stdout
    if action == "status":
        print(dns_report(response))
        print("site-network-exclude-dns  " + "  ".join(exclude.settings(read_json(config["excludePolicy"]))))
    else:
        print(f"dnsdist: expunged {int(response.strip())} entries")
        if subprocess.run([config["systemctl"], "is-active", "--quiet", "systemd-resolved.service"]).returncode == 0:
            subprocess.run([config["resolvectl"], "flush-caches"], check=True)
            print("systemd-resolved: caches flushed")
    return 0


def logs(args, config):
    import subprocess
    units = LOG_UNITS.get(args.group)
    if units is None:
        units = (*LOG_UNITS["dns"], *LOG_UNITS["proxy"], *LOG_UNITS["tunnel"],
                 "site-network-policy", "site-network-veto-reconcile")
    journal = [config["journalctl"], "--no-pager", "-n", str(args.lines)]
    for unit in units:
        journal.extend(["-u", unit + ".service"])
    tail = None
    if args.group in {"tunnel", "all"} and os.path.isfile(DAEMON_LOG):
        tail = [config["tail"], "-n", str(args.lines), DAEMON_LOG]
    if not args.follow:
        subprocess.run(journal, check=True)
        if tail:
            subprocess.run(tail, check=True)
        return 0
    follower = subprocess.Popen([*tail, "-F"]) if tail else None
    try:
        subprocess.run([*journal, "-f"], check=True)
    except KeyboardInterrupt:
        return 0
    finally:
        if follower:
            follower.terminate()
            follower.wait()
    return 0


def main(argv, config_file=None, self_bin=None):
    # Keep the common Waybar and terminal path free of subprocesses, config
    # traversal, argparse and imports of privileged runtime modules.
    if not argv or (argv[0] == "status" and argv[1:] in ([], ["--json"], ["--waybar"])):
        try:
            return status(argv[1:])
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"net status: {error}", file=sys.stderr)
            return 1

    from pathlib import Path
    import subprocess
    try:
        if argv[0] == "direct":
            direct = read_json(config_file)
            if argv[1:2] in (["--privileged"], ["--serve"]):
                print("net direct: invalid option", file=sys.stderr)
                return 2
            os.execv(sys.executable, [sys.executable, "-Es", direct["excludeScript"],
                                      direct["excludePolicy"], *argv[1:]])
        args = parse(argv)
        config = read_json(config_file)
        config.update(read_json(config["runtimeConfig"]))
        root = Path(config["root"])
        if os.geteuid() and not (args.command == "watch" and os.access(root / "clash-secret", os.R_OK)):
            elevate(argv, self_bin)
        if args.command in {"protect", "lock"}:
            return lockdown(args.command, config, root)
        if args.command == "watch":
            return watch(args, root, config["clash_port"])
        if args.command == "trace":
            import net_trace
            return net_trace.trace(args.target, args.connect, config, root)
        if args.command == "exit":
            return exits(args, config, root)
        if args.command == "dns":
            return dns(args.action, config)
        if args.command == "logs":
            return logs(args, config)
        command = [config["runtimeCommand"], args.command]
        if args.command == "ipv6":
            command.append(args.action)
        return subprocess.run(command).returncode
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"net {argv[0]}: {error}", file=sys.stderr)
        return 1
