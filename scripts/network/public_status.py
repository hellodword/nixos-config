"""Publish an unprivileged view of the boot-local network state."""
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import re
import subprocess
import sys

import boot_veto
import ipv6
import policy_state
from provider_groups import purpose_group
import underlay


def purpose_metadata(groups, names, selections):
    """Capture the authorization set before applying a pin to a selector."""
    pinned = {purpose_group(name, groups): choice for name, choice in selections.items() if name in groups}
    result = {}
    for name in dict.fromkeys(["proxy", *names, *groups]):
        target = purpose_group(name, groups)
        result[name] = {"target": target, "exits": list(groups.get(target, {}).get("exits", [])),
                        "pinned": pinned.get(target)}
    return result


def metadata(root):
    current = root / "current"
    saved = policy_state.read(current / "purposes-meta.json")
    if saved is not None:
        return saved
    provider = policy_state.read(current / "provider.json", {})
    if not provider:
        return {}
    network = policy_state.read(current / "network.json", {})
    return purpose_metadata(provider.get("groups", {}), network.get("_purposeGroups", []), {})


def clash(root, port, endpoint):
    """Keep the bearer token on loopback, independent of proxy environment and redirects."""
    if not port:
        raise RuntimeError("Clash API is disabled")
    token = (root / "clash-secret").read_text().strip()
    if not token:
        raise RuntimeError("Clash API token unavailable")
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
    try:
        client.request("GET", endpoint, headers={"Authorization": "Bearer " + token})
        response = client.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Clash API returned HTTP {response.status}")
        return json.load(response)
    except http.client.HTTPException as error:
        raise RuntimeError("Clash API request failed") from error
    finally:
        client.close()


def proxies(root, port):
    try:
        return clash(root, port, "/proxies")["proxies"]
    except (KeyError, ValueError, RuntimeError, OSError):
        return {}


def selection(nodes, target):
    active = nodes.get(target, {}).get("now")
    leaf, seen = target, set()
    while leaf in nodes and nodes[leaf].get("now"):
        if leaf in seen:
            return active, None
        seen.add(leaf)
        leaf = nodes[leaf]["now"]
    history = nodes.get(leaf, {}).get("history") or []
    delay = history[-1].get("delay") if history else None
    return active or None, delay if type(delay) is int and delay > 0 else None


def public_purposes(bindings, nodes):
    # Never publish arbitrary endpoint addresses, URLs or free-form API fields.
    def label(value):
        if isinstance(value, str) and re.fullmatch(r"[\w +·()\[\]-]+", value):
            return value
        return None

    result = {}
    for name, info in bindings.items():
        if not label(name):
            continue
        target = info["target"]
        active, delay = selection(nodes, target)
        result[name] = {"target": label(target), "active": label(active), "latency_ms": delay,
                        "pinned": label(info["pinned"]), "exits": [e for e in info["exits"] if label(e)]}
    return result


def service_states(tailscale):
    units = ["site-dns.service", "sing-box.service"]
    if tailscale:
        units.append("tailscaled.service")
    try:
        output = subprocess.run(["systemctl", "show", "--property=ActiveState", "--value", *units],
                                capture_output=True, text=True, timeout=1).stdout.split()
    except (OSError, subprocess.SubprocessError):
        output = []
    states = [v if v in {"active", "inactive", "failed", "reloading", "activating", "deactivating"}
              else "unknown" for v in output]
    if len(states) != len(units):
        states = ["unknown"] * len(units)
    tunnel = ipv6.tunnel_state(timeout=1)
    return {"site_dns": states[0], "sing_box": states[1], "tailscale": states[2] if tailscale else "disabled",
            "mullvad": tunnel if tunnel in {"connected", "disconnected", "connecting", "disconnecting",
                                           "error", "unavailable"} else "unknown"}


def diagnosis(status, failure):
    gate, intent = status["gate"], status["intent"]
    services, family = status["services"], status["ipv6"]
    if gate == "closed":
        return "Network gate is closed", "net logs"
    if family["phase"] != "ready" or family["guard"] != {"off": "active", "on": "inactive",
                                                         "underlay": "underlay"}[family["mode"]]:
        return "IPv6 transition or packet guard incomplete", "net ipv6 status"
    if services["site_dns"] != "active":
        return "DNS service unavailable", "net logs dns"
    if intent == "protect":
        if not status["underlay"]:
            return "Physical link offline", "Check the physical connection"
        if not services["sing_box_expected"]:
            return "Proxy provider missing", "Install the provider and run net apply"
        if services["sing_box"] != "active":
            return "Proxy service unavailable", "net logs proxy"
        if services["mullvad"] != "connected":
            return "Tunnel disconnected", "net logs tunnel"
    if gate != intent:
        return "Network gate differs from intent", "net " + intent
    if failure and not failure.get("resolved"):
        if failure.get("phase") == "candidate validation":
            return "Policy validation failed", "net check"
        if failure.get("phase") == "policy activation":
            return "Policy activation failed", "net logs"
    return None, None


def snapshot(root, *, clash_port=None, tailscale=None):
    defaults = ipv6.configuration()
    if tailscale is None:
        tailscale = defaults.get("tailscale", False)
    if clash_port is None:
        clash_port = defaults.get("clashPort")
    current = root / "current"
    gate = boot_veto.current_mode(root)
    connected = policy_state.connected(root)
    observed = policy_state.read(underlay.STATE)
    family = ipv6.state(root) or defaults
    mode = ipv6.record_mode(family)
    try:
        guard = ipv6.guard_status()
    except (OSError, ValueError, subprocess.SubprocessError):
        guard = "unknown"
    services = service_states(tailscale)
    services["sing_box_expected"] = connected and bool(observed) and (current / "provider.json").is_file()
    nodes = proxies(root, clash_port) if services["sing_box"] == "active" else {}
    summary = policy_state.read(current / "summary.json", {})
    status = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gate": gate, "intent": "protect" if connected else "lock",
        "generation": summary.get("generation"),
        "underlay": {k: observed[k] for k in ("interface", "gateway", "ipv4", "ipv6")
                     if k in observed} if observed else None,
        "ipv6": {"mode": mode, "label": ipv6.MODE_TEXT[mode], "guard": guard, "phase": family.get("phase", "ready")},
        "services": services, "purposes": public_purposes(metadata(root), nodes),
    }
    status["issue"], status["suggested_action"] = diagnosis(status, policy_state.read(root / "last-error.json"))
    return status


def refresh(root, **options):
    """Serialize publishers independently of activation and veto locks."""
    root = Path(root)
    try:
        with policy_state.locked(root / ".status.lock"):
            data = snapshot(root, **options)
            policy_state.save(root / "public-status.json", data, public=True)
            return True
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
        # A diagnostic failure must never change the outcome of a gate transition.
        print("Unable to refresh public network status", file=sys.stderr)
        return False
