"""Compile ordered DNS decisions, sequential resolver pools and transport requests."""
import copy
import ipaddress
import json
import re
import domain_policy
from provider_groups import purpose_group


def lua(value):
    if isinstance(value, str):
        # JSON's unicode escapes are not Lua escapes. Our strings are ASCII.
        if not value.isascii():
            raise ValueError("use ASCII / IDNA names in network policy")
        return json.dumps(value)
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "{" + ",".join(map(lua, value)) + "}"
    return "{" + ",".join(f"[{lua(k)}]={lua(v)}" for k, v in value.items()) + "}"


def endpoint(address, port):
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def server_options(group, tag, order, upstream, address, ca_store):
    options = {
        "name": tag, "address": address, "pool": [group, tag], "order": order,
        "tcpConnectTimeout": 2, "tcpSendTimeout": 2, "tcpRecvTimeout": 2,
        "healthCheckMode": "lazy", "checkInterval": 3, "checkTimeout": 2000,
        "maxCheckFailures": 1, "rise": 1, "lazyHealthCheckSampleSize": 8,
        "lazyHealthCheckMinSampleCount": 1, "lazyHealthCheckThreshold": 25,
        "lazyHealthCheckFailedInterval": 3, "lazyHealthCheckUseExponentialBackOff": False,
        "lazyHealthCheckMode": "TimeoutOrServFail",
    }
    if upstream["protocol"] in {"https", "tls"}:
        options.update(tls="openssl", subjectName=upstream["serverName"],
                       validateCertificates=True, caStore=ca_store)
        if upstream["protocol"] == "https":
            options["dohPath"] = upstream.get("path", "/dns-query")
    elif upstream["protocol"] == "tcp":
        options["tcpOnly"] = True
    return options


def plan_resolvers(config, ipv4_only=False):
    """One ordered pool and one cache per resolver and egress combination."""
    if not {"cn", "global"} <= config.get("groups", {}).keys():
        raise ValueError("DNS policy requires both cn and global resolver groups")
    occupied = set()

    def reserve(port):
        if type(port) is not int or not 1024 <= port <= 65535 or port in occupied:
            raise ValueError("DNS internal ports must be distinct and unprivileged")
        occupied.add(port)
        return port

    front = reserve(config.get("frontPort", 5300))
    bootstrap = reserve(config.get("bootstrapPort", 5301))
    client = reserve(config.get("clientPort", 5302))
    alloc = None
    if config.get("fakeIP", config.get("allocPort") is not None):
        alloc = reserve(config.get("allocPort", 5303))
    if config.get("controlPort") and config.get("controlKeyFile"):
        reserve(config["controlPort"])
    listeners = [("127.0.0.1", port) for port in (front, bootstrap, client)]
    if not ipv4_only:
        listeners.extend([("::1", front), ("::1", client)])
    if config.get("ingressIPv4"):
        listeners.append((str(ipaddress.IPv4Address(config["ingressIPv4"])), 53))
        if not ipv4_only and config.get("ingressIPv6"):
            listeners.append((str(ipaddress.IPv6Address(config["ingressIPv6"])), 53))

    tunnels, groups = [], []
    aliases, unique = {}, {}
    tunnel_groups = set(config.get("tunnelGroups", []))
    ca_store = config.get("caStore", "/etc/ssl/certs/ca-certificates.crt")
    leg_index = 0
    # Prefer the stable built-in pool names when a purpose uses the same exit.
    for group in dict.fromkeys(["cn", "global", *config["groups"]]):
        settings = config["groups"][group]
        outbound = None
        if group in tunnel_groups:
            outbound = settings.get("outbound", "direct" if group == "cn" else "proxy")
        upstreams = [upstream for upstream in settings["upstreams"]
                     if not ipv4_only or ipaddress.ip_address(upstream["address"]).version == 4]
        if not upstreams:
            raise ValueError(f"{group}: no DNS upstream for the selected address family")
        ecs4 = str(ipaddress.IPv4Network(settings.get("ecs4", "0.0.0.0/0")))
        ecs6 = str(ipaddress.IPv6Network(settings.get("ecs6", "::/0")))
        signature = json.dumps([outbound, upstreams, ecs4, ecs6], sort_keys=True)
        aliases[group] = unique.setdefault(signature, group)
        if aliases[group] != group:
            continue
        legs = []
        for order, upstream in enumerate(upstreams, start=1):
            ip = str(ipaddress.ip_address(upstream["address"]))
            port = upstream["port"]
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("invalid encrypted DNS upstream port")
            if upstream["protocol"] not in {"tls", "https"} or not upstream.get("serverName"):
                raise ValueError("public DNS must use authenticated DoT or DoH")
            tag = f"dns-{group}-{leg_index}"
            leg_index += 1
            address = endpoint(ip, port)
            if outbound is not None:
                listen = reserve(config.get("tunnelPortBase", 5600) + len(tunnels))
                tunnels.append({"tag": tag, "listen_port": listen, "address": ip,
                                "port": port, "outbound": outbound, "network": "tcp"})
                address = endpoint("127.0.0.1", listen)
            options = server_options(group, tag, order, upstream, address, ca_store)
            options["useClientSubnet"] = True
            legs.append({"options": options, "upstream": upstream})
        groups.append({"name": group, "legs": legs, "ecs4": ecs4, "ecs6": ecs6})
    return {"front": front, "bootstrap": bootstrap, "client": client, "alloc": alloc,
            "listeners": listeners, "aliases": aliases, "groups": groups, "transports": tunnels}


# A restart goes directly to dr.pool. Each server therefore needs a pool of
# its own, with the same cache as the group used by the original request.
POOL_RULES = """
setServerPolicy(firstAvailable)
setServFailWhenNoServer(true)
getPool("_exhausted")
local caches, failoverCounts = {}, {}
local ecsOptions = {}
local function makePool(group, tags)
  local pc = newPacketCache(10000, {maxTTL=86400, minTTL=0, maxNegativeTTL=60, temporaryFailureTTL=0, dontAge=false})
  caches[group] = pc
  failoverCounts[group] = 0
  getPool(group):setCache(pc)
  for _, tag in ipairs(tags) do getPool(tag):setCache(pc) end
end

local function orderedServers(group)
  local servers = {}
  for _, srv in pairs(getPoolServers(group)) do table.insert(servers, srv) end
  table.sort(servers, function(a, b) return a.order < b.order end)
  return servers
end

local function maybeRetry(dr)
  local group = dr:getTag("base_pool")
  if dr:getTag("retried") == "" then
    local backupTag
    for _, srv in ipairs(orderedServers(group)) do
      if srv:isUp() then
        local second = backupTag ~= nil
        backupTag = srv:getName()
        if second then break end
      end
    end
    if backupTag then
      dr:setTag("retried", "1")
      failoverCounts[group] = failoverCounts[group] + 1
      dr.pool = backupTag
      dr:restart()
      return DNSResponseAction.None
    end
  end
  -- A timeout has no answer packet to edit. Dispatch to an empty pool
  -- to synthesize SERVFAIL without sending another upstream request.
  dr.pool = "_exhausted"
  dr:restart()
  return DNSResponseAction.None
end

local valid = OrRule({ERCodeRule(DNSRCode.NOERROR), ERCodeRule(DNSRCode.NXDOMAIN)})
addResponseAction(AndRule({TagRule("base_pool"), NotRule(valid)}), LuaResponseAction(maybeRetry))
addTimeoutResponseAction(TagRule("base_pool"), LuaResponseAction(maybeRetry))

local function routeReal(rule, group, ecs4, ecs6)
  if ecs4 then
    addAction(rule, SetECSOverrideAction(true))
    addAction(rule, SetECSAction(ecs4, ecs6))
  end
  addAction(rule, LuaAction(function(dq)
    -- The restart snapshot precedes dnsdist's own ECS rewrite. Include
    -- non-default prefixes in it so the backup uses the same cache key.
    if ecs4 and (ecsOptions[ecs4] or ecsOptions[ecs6]) then
      local option = ecsOptions[dq.remoteaddr:isIPv4() and ecs4 or ecs6]
      if option then dq:setEDNSOption(8, option) end
    end
    dq:setRestartable()
    dq:setTag("base_pool", group)
    return DNSAction.None
  end))
  addAction(rule, PoolAction(group))
end
"""


def render_pool(group, servers):
    tags = [server["name"] for server in servers]
    return [*(f"newServer({lua(server)})" for server in servers),
            f"makePool({lua(group)}, {lua(tags)})"]


CONTROL_FUNCTIONS = r"""
function dumpDnsStatus()
  local lines = {}
  for _, group in ipairs(groupNames) do
    for _, srv in ipairs(orderedServers(group)) do
      local name = srv:getName()
      local info = upstreams[name]
      table.insert(lines, table.concat({"SRV", group, name, srv.order, info.protocol,
        info.address, srv:isUp() and "UP" or "DOWN", srv:getQueries(), srv:getDrops()}, "|"))
    end
    local stats = caches[group]:getStats()
    table.insert(lines, table.concat({"POOL", group, stats.entries, stats.hits,
      stats.misses, failoverCounts[group]}, "|"))
  end
  return table.concat(lines, "\n")
end

function flushAllCaches()
  local count = 0
  for _, pc in pairs(caches) do
    local before = pc:getStats().entries
    pc:expungeByName(newDNSName("."), DNSQType.ANY, true)
    count = count + before - pc:getStats().entries
  end
  return tostring(count)
end
"""


def render_control(config, groups):
    info = {}
    for group in groups:
        for leg in group["legs"]:
            upstream = leg["upstream"]
            info[leg["options"]["name"]] = {"protocol": upstream["protocol"],
                                            "address": endpoint(upstream["address"], upstream["port"])}
    # The isolated --check-config unit has no access to runtime credentials.
    return [
        "if not inConfigCheck() then",
        f"  local keyFile = assert(io.open({lua(config['controlKeyFile'])}, 'r'))",
        "  setKey(assert(keyFile:read('*l')))",
        "  keyFile:close()",
        f"  controlSocket('127.0.0.1:{config['controlPort']}')",
        "end",
        f"local groupNames = {lua([group['name'] for group in groups])}",
        f"local upstreams = {lua(info)}",
        CONTROL_FUNCTIONS,
    ]


def fakeip_exclusions(exclusions):
    if (not isinstance(exclusions, dict) or set(exclusions) - {"domain", "domain_suffix"}
            or any(not isinstance(values, list) for values in exclusions.values())):
        raise ValueError("FakeIP exclusions require domain and domain_suffix arrays")
    names = {key: values for key, values in exclusions.items() if values}
    names["domain_suffix"] = ["lan", "local", "localhost", "home.arpa", "ts.net",
                              "tailscale.com", "tailscale.io", *names.get("domain_suffix", [])]
    return domain_policy.condition(names, "FakeIP exclusions", {})


def render_dnsdist(config, model, plan, ipv4_only=False):
    """Apply each domain decision before selecting a listener-specific answer."""
    lines = [
        "-- Generated from ordered sing-box route fragments.",
        "setACL({'0.0.0.0/0', '::/0'})",
        # Restarted queries bypass the action chain, including SetECSAction.
        "setECSSourcePrefixV4(0)", "setECSSourcePrefixV6(0)",
        "setSecurityPollSuffix('')", "setRingBuffersSize(0)",
        "setUDPTimeout(6)", "setVerbose(false)", POOL_RULES,
        "local function exactNames(values)",
        "  local names = newDNSNameSet()",
        "  for _, name in ipairs(values) do names:add(newDNSName(name)) end",
        "  return QNameSetRule(names)",
        "end",
    ]
    for i, (address, port) in enumerate(plan["listeners"]):
        bind = "setLocal" if i == 0 else "addLocal"
        lines.append(f"{bind}({lua(endpoint(address, port))})")
    groups = {group["name"]: group for group in plan["groups"]}
    for prefix in sorted({group[key] for group in groups.values() for key in ("ecs4", "ecs6")}):
        subnet = ipaddress.ip_network(prefix)
        if subnet.prefixlen:
            # RFC 7871 family, source prefix length, scope and significant octets.
            address = subnet.network_address.packed[:(subnet.prefixlen + 7) // 8]
            data = [0, 1 if subnet.version == 4 else 2, subnet.prefixlen, 0, *address]
            lines.append(f"ecsOptions[{lua(prefix)}] = string.char({','.join(map(str, data))})")
    for group in groups.values():
        lines.extend(render_pool(group["name"], [leg["options"] for leg in group["legs"]]))
    if config.get("controlPort") and config.get("controlKeyFile"):
        lines.extend(render_control(config, plan["groups"]))
    tailnet = config.get("tailnetUpstream")
    if tailnet:
        address = endpoint(tailnet["address"], tailnet.get("port", 53))
        lines.append("newServer(" + lua({"name": "dns-tailnet", "address": address,
                     "pool": "tailnet", "healthCheckMode": "up"}) + ")")

    def combine(operator, items):
        if not items:
            return "NotRule(AllRule())"
        return items[0] if len(items) == 1 else operator + "({" + ",".join(items) + "})"

    def selector(rule):
        if rule.get("type") == "logical":
            result = combine("AndRule" if rule["mode"] == "and" else "OrRule", [selector(child) for child in rule["rules"]])
        else:
            items = []
            if "domain" in rule:
                items.append(f"exactNames({lua(rule['domain'])})")
            if "domain_suffix" in rule:
                suffixes = [name for name in rule["domain_suffix"] if not name.startswith(".")]
                if suffixes:
                    items.append(f"SuffixMatchNodeRule({lua(suffixes)})")
                items.extend(f"AndRule({{SuffixMatchNodeRule({lua(name[1:])}),NotRule(QNameRule({lua(name[1:])}))}})"
                             for name in rule["domain_suffix"] if name.startswith("."))
            for pattern in rule.get("domain_regex", []) + [re.escape(word) for word in rule.get("domain_keyword", [])]:
                items.append(f"RE2Rule({lua(model['regexes'][pattern])})")
            items.extend(set_selectors[tag] for tag in rule.get("rule_set", []))
            result = combine("OrRule", items)
        return f"NotRule({result})" if rule.get("invert", False) else result

    set_selectors = {}
    for index, (tag, rules) in enumerate(model["sets"].items()):
        # Each scope also bounds Lua's number of local variables.
        lines.append(f"local rs{index}; do")
        value = combine("OrRule", [selector(rule) for rule in rules])
        lines.extend([f"rs{index} = {value}", "end"])
        set_selectors[tag] = f"rs{index}"

    lines.extend([
        "addAction(EDNSOptionRule(8), RCodeAction(DNSRCode.REFUSED))",
        "addAction(SuffixMatchNodeRule({'18.198.in-addr.arpa', '19.198.in-addr.arpa', "
        "'0.0.0.0.2.0.0.0.1.0.0.2.ip6.arpa'}), RCodeAction(DNSRCode.NXDOMAIN))",
    ])
    empty = ["HTTPS", "SVCB"] + (["AAAA"] if ipv4_only else [])
    lines.append("local empty = " + combine("OrRule", [f"QTypeRule(DNSQType.{kind})" for kind in empty]))
    if plan["alloc"]:
        exclude = selector(fakeip_exclusions(config.get("fakeip_exclusions", {})))
        types = ["A"] if ipv4_only else ["A", "AAAA"]
        address_query = combine("OrRule", [f"QTypeRule(DNSQType.{kind})" for kind in types])
        lines.extend([
            "newServer(" + lua({"name": "fakeip-alloc", "address": endpoint("127.0.0.1", plan["alloc"]),
                                "pool": "fakeip", "healthCheckMode": "up"}) + ")",
            # dnsdist 2.1.3 exposes the selected pool on DNSResponse.
            "local function PoolRule(name) return LuaRule(function(dr) return dr.pool == name end) end",
            'addResponseAction(PoolRule("fakeip"), LimitTTLResponseAction(1, 5))',
            f"local client = OrRule({{DSTPortRule({plan['client']}), DSTPortRule(53)}})",
            f"local allocate = AndRule({{client, {address_query}, NotRule({exclude})}})",
        ])

    def real(match, name):
        group = groups[plan["aliases"][name]]
        lines.append(f"routeReal({match}, {lua(group['name'])}, {lua(group['ecs4'])}, {lua(group['ecs6'])})")

    def decision(match, outbound, location):
        lines.extend(["do", f"local selected = {match}"])
        if outbound in {"private", "reject"}:
            lines.append("addAction(selected, RCodeAction(DNSRCode.NXDOMAIN))")
        else:
            lines.append("addAction(AndRule({empty, selected}), RCodeAction(DNSRCode.NOERROR))")
            if outbound == "tailnet":
                if not tailnet:
                    raise ValueError(f"{location}: tailnet requires a DNS upstream binding")
                lines.append("addAction(selected, PoolAction('tailnet'))")
            else:
                real(f"AndRule({{DSTPortRule({plan['bootstrap']}), selected}})", "cn")
                if plan["alloc"]:
                    lines.append("addAction(AndRule({selected, allocate}), PoolAction('fakeip'))")
                real("selected", {"direct": "cn", "proxy": "global"}.get(outbound, outbound))
        lines.append("end")

    for rule, provenance in zip(model["route"]["rules"], model["summary"]["rules"]):
        decision(selector(rule), rule.get("outbound", "reject"), provenance["rule"])
    decision("AllRule()", model["route"]["final"], model["summary"]["final_source"])
    return "\n".join(lines) + "\n"


def compile_policy(config, destination, model=None, ipv4_only=False):
    model = model or domain_policy.compile_policy(config, include_connections=False)
    plan = plan_resolvers(config, ipv4_only)
    dnsdist = render_dnsdist(config, model, plan, ipv4_only)
    destination.mkdir(parents=True, exist_ok=True)
    files = {"dns-groups.json": plan["aliases"], "summary.json": model["summary"]}
    for name, value in files.items():
        indent = None if name == "dns-groups.json" else 2
        (destination / name).write_text(json.dumps(value, indent=indent) + "\n")
    (destination / "dnsdist.conf").write_text(dnsdist)
    return plan["listeners"], plan["transports"]


def bind_groups(config, provider):
    """Send each DNS tunnel through the same selector as its application's traffic."""
    config = copy.deepcopy(config)
    purposes = config.get("purposeGroups", [])
    if not purposes:
        return config
    groups = provider.get("groups", {})
    for purpose in ["proxy", *purposes]:
        group = "global" if purpose == "proxy" else purpose
        config["groups"][group]["outbound"] = purpose_group(purpose, groups)
    return config
