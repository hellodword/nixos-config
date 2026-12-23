"""Keep Docker's local bridges reachable while Internet traffic follows host policy."""
import argparse
import http.client
import ipaddress
import json
import os
from pathlib import Path
import selectors
import socket
import subprocess
import sys

import ipv6
from mullvad_contract import CT_MARK_HEX, MARK_HEX

TABLE = "site_containers"
ROUTE_TABLE = "64500"
PRIORITY = "94"
PROTOCOL = "99"
NEIGHBOR_COMMENT = "site-container-neighbors"
RECONCILE_ATTEMPTS = 3


def run(*args, check=True, data=None):
    return subprocess.run(args, input=data, text=True, capture_output=True, check=check, timeout=10)


class Docker(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/run/docker.sock")


def bridge_inventory(ipv6_pending):
    connection = Docker("localhost", timeout=10)
    try:
        connection.request("GET", "/networks")
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Docker network inventory: HTTP {response.status}")
        networks = json.load(response)
    finally:
        connection.close()
    bridges = set()
    gateways = []
    only4 = ipv6.ipv4_only()
    reconcile = False
    addresses = {link["ifname"]: {str(ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}"))
                               for a in link["addr_info"] if a["family"] == "inet6"}
                 for link in json.loads(run("ip", "-j", "address", "show").stdout)}
    for network in networks:
        if network["Driver"] != "bridge" or network.get("Internal"):
            continue
        name = (network.get("Options") or {}).get("com.docker.network.bridge.name")
        name = name or ("docker0" if network["Name"] == "bridge" else "br-" + network["Id"][:12])
        if name not in addresses:
            continue
        bridges.add(name)
        # Disabling IPv6 removes bridge addresses in the host namespace.
        # Docker retains its IPAM configuration and the containers' addresses;
        # restore its gateway when the host enables IPv6 again.
        disabled = ipv6.SYSCTL / name / "disable_ipv6"
        try:
            ipv6_enabled = disabled.read_text().strip() == "0"
        except FileNotFoundError:
            continue
        if ipv6_enabled:
            if only4:
                reconcile = True
                continue
            for ipam in network.get("IPAM", {}).get("Config") or []:
                gateway = ipam.get("Gateway")
                if gateway and ipaddress.ip_address(gateway).version == 6:
                    prefix = ipaddress.ip_network(ipam["Subnet"]).prefixlen
                    address = str(ipaddress.ip_interface(f"{gateway}/{prefix}"))
                    if address not in addresses[name]:
                        gateways.append((name, address))
    if reconcile and ipv6_pending is not None:
        # Docker may enable IPv6 explicitly while creating a bridge. The mode
        # coordinator owns host sysctls and serializes changes with on/off.
        ipv6_pending.touch()
    return sorted(bridges), gateways


def bridge_routes(bridges):
    routes = {}
    for family in ("-4", "-6"):
        for route in json.loads(run("ip", family, "-j", "route", "show", "table", "main").stdout):
            if route.get("dev") not in bridges or route.get("dst", "default") == "default" or route.get("gateway"):
                continue
            network = ipaddress.ip_network(route["dst"])
            if network.is_link_local or network.is_multicast:
                continue
            routes[family, str(network)] = (route["dev"], route.get("prefsrc"))
    return routes


def rules(action):
    for family in ("-4", "-6"):
        current = json.loads(run("ip", family, "-N", "-j", "rule", "show").stdout)
        owned = any(str(r.get("table")) == ROUTE_TABLE and str(r.get("protocol")) == PROTOCOL
                    and str(r.get("priority")) == PRIORITY for r in current)
        if (action == "add" and not owned) or (action == "del" and owned):
            run("ip", family, "rule", action, "pref", PRIORITY, "table", ROUTE_TABLE, "protocol", PROTOCOL)


def table_routes(family):
    result = run("ip", family, "-j", "route", "show", "table", ROUTE_TABLE, check=False)
    if result.returncode and "FIB table does not exist" in result.stderr:
        return {}
    result.check_returncode()
    return {r["dst"]: (r.get("dev"), r.get("prefsrc")) for r in json.loads(result.stdout)}


def missing_device(message, device):
    return message in (f'Cannot find device "{device}"', "RTNETLINK answers: No such device")


class TopologyChanged(Exception):
    """A failed update no longer targets the observed bridge or route."""


def restore_gateways(gateways):
    for device, address in gateways:
        try:
            run("ip", "-6", "address", "replace", address, "dev", device)
        except subprocess.CalledProcessError as error:
            message = (error.stderr or "").strip()
            if not missing_device(message, device) and message != "Error: ipv6: device is going away.":
                raise
            if (device, address) in bridge_inventory(None)[1]:
                raise
            raise TopologyChanged from error


def routing(desired):
    for family in ("-4", "-6"):
        current = table_routes(family)
        for (version, prefix), (device, source) in desired.items():
            if version != family:
                continue
            if current.pop(prefix, None) == (device, source):
                continue
            try:
                run("ip", family, "route", "replace", "table", ROUTE_TABLE, prefix,
                    "dev", device, "proto", PROTOCOL, *(["src", source] if source else []))
            except subprocess.CalledProcessError as error:
                message = (error.stderr or "").strip()
                # Connected routes use different Netlink diagnostics for each family.
                down, invalid_source = {
                    "-4": ("Error: Device for nexthop is not up.", "Error: Invalid prefsrc address."),
                    "-6": ("Error: Nexthop device is not up.", "Error: Invalid source address."),
                }[family]
                if not (missing_device(message, device) or message == down or (source and message == invalid_source)):
                    raise
                bridges, _ = bridge_inventory(None)
                if bridge_routes(bridges).get((family, prefix)) == (device, source):
                    raise
                raise TopologyChanged from error
        for prefix, target in current.items():
            try:
                run("ip", family, "route", "del", "table", ROUTE_TABLE, prefix, "proto", PROTOCOL)
            except subprocess.CalledProcessError as error:
                absent = ("RTNETLINK answers: No such process", "Error: FIB table does not exist.")
                if (error.stderr or "").strip() not in absent:
                    raise
                if table_routes(family).get(prefix) == target:
                    raise
                raise TopologyChanged from error


def reconcile(ipv6_pending):
    # Docker can prune a bridge between inventory and an ip write. Recompute
    # only after confirming the failed target changed, keeping live routes in place.
    for attempt in range(1, RECONCILE_ATTEMPTS + 1):
        try:
            bridges, gateways = bridge_inventory(ipv6_pending)
            restore_gateways(gateways)
            routes = bridge_routes(bridges)
            routing(routes)
            return bridges, routes
        except TopologyChanged as change:
            if attempt == RECONCILE_ATTEMPTS:
                raise change.__cause__


def firewall(bridges, routes, lockdown):
    interfaces = ", ".join(json.dumps(name) for name in bridges)
    local_output = []
    if lockdown:
        # OUTPUT retains the original interface after Docker's DNAT. Match the
        # translated destination against the bridge routes we actually own.
        for family, protocol in (("-4", "ip"), ("-6", "ip6")):
            prefixes = sorted(prefix for version, prefix in routes if version == family)
            if prefixes:
                local_output.append(f"{protocol} daddr {{ {', '.join(prefixes)} }} "
                                    f"ct mark set {CT_MARK_HEX} meta mark set {MARK_HEX}")
    contents = f"""table inet {TABLE} {{
    set bridges {{ type ifname; {('elements = { ' + interfaces + ' };') if bridges else ''} }}
    chain output {{
        type route hook output priority -90; policy accept;
        {chr(10).join(local_output)}
    }}
    chain prerouting {{
        type filter hook prerouting priority -160; policy accept;
        {(f'iifname "br-site-direct" ct mark set {CT_MARK_HEX} meta mark set {MARK_HEX}') if lockdown else ''}
    }}
    chain forward {{
        type filter hook forward priority -15; policy accept;
        {(f'iifname @bridges oifname @bridges ct mark set {CT_MARK_HEX}') if lockdown else ''}
    }}
}}
"""
    exists = run("nft", "list", "table", "inet", TABLE, check=False).returncode == 0
    run("nft", "-f", "-", data=(f"delete table inet {TABLE}\n" if exists else "") + contents)


def bridge_set(table, bridges):
    # nftables reload recreates declared sets. Compare their actual contents,
    # so the ordinary Docker networks are restored without replacing DNS rules.
    result = run("nft", "-j", "list", "set", "inet", table, "docker_bridges", check=False)
    if result.returncode:
        return
    current = next(item["set"].get("elem", []) for item in json.loads(result.stdout)["nftables"] if "set" in item)
    if sorted(current) != bridges:
        commands = f"flush set inet {table} docker_bridges\n"
        if bridges:
            commands += f"add element inet {table} docker_bridges {{ " + ", ".join(json.dumps(name) for name in bridges) + " }\n"
        run("nft", "-f", "-", data=commands)


def neighbor_rules():
    result = run("nft", "-a", "-j", "list", "table", "inet", "mullvad", check=False)
    if result.returncode:
        return None
    return sorted((rule["chain"], rule["handle"])
                  for item in json.loads(result.stdout)["nftables"]
                  if (rule := item.get("rule", {})).get("comment") == NEIGHBOR_COMMENT)


def neighbors(bridges, previous):
    # NDP is untracked, so connection marks cannot allow it through Mullvad.
    # Docker uses subnet gateways as well as link-local neighbors. Keep only
    # their link-scoped solicitation/advertisement rules in the active table.
    owned = neighbor_rules()
    if owned is None:
        return None
    current = (tuple(bridges), tuple(owned))
    if current == previous and len(owned) == (3 if bridges else 0):
        return current
    commands = [f"delete rule inet mullvad {chain} handle {handle}" for chain, handle in owned]
    if bridges:
        interfaces = ", ".join(json.dumps(name) for name in bridges)
        incoming, outgoing = f"iifname {{ {interfaces} }}", f"oifname {{ {interfaces} }}"
        for chain, direction in (("input", incoming), ("output", outgoing),
                                 ("forward", incoming + " " + outgoing)):
            commands.append(f'insert rule inet mullvad {chain} {direction} '
                            'ip6 hoplimit 255 icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } '
                            f'icmpv6 code 0 counter accept comment "{NEIGHBOR_COMMENT}"')
    if commands:
        run("nft", "-f", "-", data="\n".join(commands) + "\n")
    return tuple(bridges), tuple(neighbor_rules() or [])


def notify():
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.connect("\0" + address[1:] if address.startswith("@") else address)
            channel.sendall(b"READY=1")


def ensure_site_direct():
    inspected = run("docker", "network", "inspect", "site-direct", check=False)
    if inspected.returncode:
        run("docker", "network", "create", "--driver", "bridge",
            "--label", "org.nixos-config.service=site-direct",
            "--opt", "com.docker.network.bridge.name=br-site-direct", "site-direct")
        inspected = run("docker", "network", "inspect", "site-direct")
    direct = json.loads(inspected.stdout)[0]
    if (
        direct["Driver"] != "bridge"
        or direct.get("Internal")
        or direct.get("Options", {}).get("com.docker.network.bridge.name") != "br-site-direct"
    ):
        raise RuntimeError("site-direct must use the non-internal br-site-direct Docker bridge")


def watch(dns, lockdown, local_access, ipv6_pending):
    if lockdown:
        ensure_site_direct()
    # Subscribe before the initial inventory. Periodic reconciliation also
    # observes address-family changes and an administrator's firewall reload.
    commands = [("docker", "events", "--filter", "type=network", "--format", "{{json .}}"),
                ("ip", "monitor", "link", "address", "route")]
    if lockdown or local_access or dns:
        commands.append(("nft", "monitor", "ruleset"))
    processes = []
    try:
        with selectors.DefaultSelector() as selector:
            for command in commands:
                process = subprocess.Popen(command, stdout=subprocess.PIPE)
                processes.append(process)
                os.set_blocking(process.stdout.fileno(), False)
                selector.register(process.stdout, selectors.EVENT_READ)
            previous = None
            previous_neighbors = None
            notified = False
            rules("add")
            while True:
                if lockdown:
                    ensure_site_direct()
                bridges, routes = reconcile(ipv6_pending)
                current = (bridges, routes)
                if current != previous or run("nft", "list", "table", "inet", TABLE, check=False).returncode:
                    firewall(bridges, routes, lockdown)
                    print(f"Docker local routing: {len(bridges)} bridges, {len(routes)} routes", flush=True)
                    previous = current
                if dns:
                    bridge_set("site_dns", bridges)
                if local_access:
                    bridge_set("site_local_access", bridges)
                if lockdown:
                    previous_neighbors = neighbors(bridges, previous_neighbors)
                if not notified:
                    notify()
                    notified = True
                for key, _ in selector.select(timeout=10):
                    if not os.read(key.fileobj.fileno(), 65536):
                        raise RuntimeError("network event stream ended")
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)


def stop():
    bridge_set("site_dns", [])
    bridge_set("site_local_access", [])
    neighbors([], None)
    rules("del")
    for family in ("-4", "-6"):
        run("ip", family, "route", "flush", "table", ROUTE_TABLE, "proto", PROTOCOL)
    if run("nft", "list", "table", "inet", TABLE, check=False).returncode == 0:
        run("nft", "delete", "table", "inet", TABLE)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["run", "stop"])
    parser.add_argument("--dns", action="store_true")
    parser.add_argument("--lockdown", action="store_true")
    parser.add_argument("--local-access", action="store_true")
    parser.add_argument("--ipv6-pending", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "run":
            watch(args.dns, args.lockdown, args.local_access, args.ipv6_pending)
        else:
            stop()
    except (OSError, ValueError, RuntimeError, http.client.HTTPException, subprocess.SubprocessError) as error:
        print(f"Docker local networking: {error}", file=sys.stderr)
        if isinstance(error, subprocess.CalledProcessError):
            print(error.stderr, file=sys.stderr)
        sys.exit(1)
