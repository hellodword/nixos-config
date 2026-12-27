"""Apply domain classification and optional DNS transports to sing-box."""
import copy
import domain_policy


def assemble(base, policy, transports=(), model=None, ipv4_only=False):
    base = copy.deepcopy(base)
    defaults = base.pop("_connectionFragments", {})
    model = model or domain_policy.compile_policy(policy | {"connectionFragments": defaults | policy.get("connectionFragments", {})})
    if ipv4_only:
        base["_ipv4Only"] = True
        base["inbounds"] = [inbound for inbound in base["inbounds"] if ":" not in inbound.get("listen", "")]
    present = {item["tag"] for item in base["inbounds"] + base.get("endpoints", [])}
    clients = [tag for tag in ("transparent", "mixed", "mixed-v6") if tag in present]
    rules = []
    fakeip = base.pop("_fakeIP", False)
    if fakeip:
        rules.append({"inbound": ["alloc-in"], "query_type": ["A", "AAAA"],
                      "action": "route", "server": "dns-fakeip"})
    if clients:
        rules.append({"inbound": clients, "action": "route", "server": "dns-client"})
    base["dns"].update(rules=rules, final="dns-policy")
    tunnels = []
    for transport in transports:
        inbound = {"type": "direct", "tag": transport["tag"], "listen": "127.0.0.1",
                   "listen_port": transport["listen_port"], "override_address": transport["address"],
                   "override_port": transport["port"]}
        if "network" in transport:
            inbound["network"] = transport["network"]
        base["inbounds"].append(inbound)
        tunnels.append({"inbound": [transport["tag"]], "action": "route", "outbound": transport["outbound"]})
    route = model["connection_route"]
    # Keep the allocator hijack first, ahead of transport and sniff rules.
    index = 1 if fakeip else 0
    base["route"]["rules"][index:index] = tunnels
    base["route"]["rules"].extend(route["rules"])
    base["route"]["rule_set"] = route["rule_set"]
    base["route"]["final"] = route["final"]
    base["_purposeGroups"] = policy.get("purposeGroups", [])
    return base
