#!/usr/bin/env python3
"""Validate and apply local domain overrides without changing network protection."""
import argparse
import base64
from contextlib import contextmanager
import difflib
import grp
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time

import domain_policy
import dns_policy as compiler
import assemble as assembler
import render as renderer
from provider_groups import apply_selections
import ipv6
import underlay
import policy_state
import boot_veto
import public_status

DNS = "site-dns.service"
PROXY = "sing-box.service"
SERVICE_FILES = {
    DNS: ["dnsdist.conf"],
    PROXY: ["network.json", "provider.json"],
}
CONNECT = "site-network-connect.service"
VALIDATION_ATTEMPTS = 3
PRIVATE_FILES = {
    "provider": "provider.json",
    "selections": "selections.json",
    "fakeip_exclude": "fakeip-exclude.jsonc",
    "wireguard_key": "gateway.key",
    "wireguard_peer": "client.pub",
}


def enabled_units(manifest):
    return {unit for unit, files in manifest.items() if any(files.values())}


def command(*args, check=True, timeout=120):
    return subprocess.run(args, check=check, capture_output=True, timeout=timeout)


def read_inputs(args):
    policy = json.loads(args.policy.read_text())
    provider_data = None
    if args.sing_box:
        if args.provider.exists():
            provider_data = domain_policy.read_json(args.provider)
            if "localChain" in provider_data:
                raise ValueError("local CHAIN credentials belong in chain.json")
            if renderer.uses_local_chain(provider_data):
                chain_file = args.provider.with_name("chain.json")
                if not chain_file.is_file():
                    raise ValueError("the chain profile needs chain.json beside the provider")
                provider_data["localChain"] = domain_policy.read_json(chain_file)
        else:
            provider_data = {"outbounds": [{"type": "http", "tag": "schema-check", "server": "192.0.2.1", "server_port": 443}]}
            if policy.get("purposeGroups"):
                provider_data.update(exits={"schema": {"paths": ["schema-check"]}},
                                     groups={name: {"exits": ["schema"], "default": "schema"}
                                             for name in ["proxy", *policy["purposeGroups"]]})
        if provider_data is not None:
            policy = compiler.bind_groups(policy, provider_data)
    base = None
    if args.base:
        base = json.loads(args.base.read_text())
        policy["fakeIP"] = base.get("_fakeIP", False)
        policy["connectionFragments"] = base.get("_connectionFragments", {}) | policy.get("connectionFragments", {})
    return policy, base, provider_data


def prepare_dns(args, stage, policy, model):
    exclude = getattr(args, "fakeip_exclude", None)
    if exclude and exclude.exists():
        policy["fakeip_exclusions"] = domain_policy.read_json(exclude, policy.get("jsoncTool", "hujsonfmt"))
    exclusions = compiler.fakeip_exclusions(policy.get("fakeip_exclusions", {})) if policy.get("fakeIP") else None
    (stage / "fakeip-exclude.json").write_text(json.dumps(exclusions) + "\n")
    listeners, transports = compiler.compile_policy(policy, stage, model, args.ipv4_only)
    command(args.dnsdist, "--check-config", "-C", str(stage / "dnsdist.conf"))
    return {DNS: listeners}, transports


def prepare_proxy(args, stage, policy, base, provider_data, model, transports):
    listeners = {}
    network = assembler.assemble(base, policy, transports, model, args.ipv4_only)
    (stage / "network.json").write_text(json.dumps(network) + "\n")
    listeners["sing-box.service"] = [(inbound["listen"], inbound["listen_port"])
                                     for inbound in network["inbounds"] if inbound.get("network") != "udp"]
    provider = stage / "provider.json"
    if args.provider.exists():
        groups = provider_data.get("groups", {})
        selection = getattr(args, "selections", None)
        pins = domain_policy.read_json(selection) if selection and selection.exists() else {}
        if not isinstance(pins, dict):
            raise ValueError("selections.json must contain a purpose to exit mapping")
        metadata = public_status.purpose_metadata(groups, policy.get("purposeGroups", []), pins)
        apply_selections(groups, pins)
        (stage / "purposes-meta.json").write_text(json.dumps(metadata) + "\n")
        (stage / "purposes-meta.json").chmod(0o640)
        # systemd loads the generation's immutable credential before dropping
        # privileges. DNS workers share policy access, not proxy credentials.
        provider.write_text(json.dumps(provider_data) + "\n")
        provider.chmod(0o600)
    validation_provider = provider
    if not provider.exists():
        validation_provider = stage / ".schema-provider.json"
        validation_provider.write_text(json.dumps(provider_data))
    try:
        renderer.render(stage / "network.json", validation_provider, stage / ".validated.json", args.sing_box,
                        wireguard_key=args.wireguard_key, wireguard_peer=args.wireguard_peer)
    finally:
        (stage / ".validated.json").unlink(missing_ok=True)
        (stage / ".schema-provider.json").unlink(missing_ok=True)
    return listeners


def prepare(args, stage):
    """Generate and validate a candidate without changing active services."""
    policy, base, provider_data = read_inputs(args)
    model = domain_policy.compile_policy(policy, args.fragments, args.connections,
        include_connections=bool(args.sing_box))
    listeners, transports = {}, []
    if args.dnsdist:
        listeners, transports = prepare_dns(args, stage, policy, model)
    if args.sing_box:
        listeners.update(prepare_proxy(args, stage, policy, base, provider_data, model, transports))
    (stage / "summary.json").write_text(json.dumps(model["summary"], indent=2) + "\n")
    manifest = {}
    for unit in listeners:
        manifest[unit] = {filename: hashlib.sha256((stage / filename).read_bytes()).hexdigest()
                          if (stage / filename).exists() else None for filename in SERVICE_FILES[unit]}
    (stage / "activation.json").write_text(json.dumps(manifest) + "\n")
    (stage / "listeners.json").write_text(json.dumps(listeners) + "\n")
    (stage / "ipv6-mode.json").write_text(json.dumps({"ipv4_only": args.ipv4_only}) + "\n")


def ensure_credentials(root, gid, clash_secret):
    """Publish per-boot secrets outside the candidate and its validation sandbox."""
    def provision(name, generate, supplied=""):
        path = root / name
        if path.is_symlink():
            raise ValueError("refusing a symlink credential")
        current = path.read_text().strip() if path.exists() else ""
        value = supplied or current or generate()
        if current == value:
            os.chown(path, 0, gid)
            path.chmod(0o640)
            return
        fd, temporary = tempfile.mkstemp(dir=root, prefix=".credential-")
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(value + "\n")
                os.fchown(fd, 0, gid)
                os.fchmod(fd, 0o640)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    provision("dnsdist-control.key", lambda: base64.b64encode(secrets.token_bytes(32)).decode("ascii"))
    if clash_secret is not None:
        source = Path(clash_secret)
        supplied = source.read_text().strip() if source.is_file() else ""
        provision("clash-secret", lambda: secrets.token_urlsafe(32), supplied)


def publish(root, generation):
    pending = root / ".current-next"
    pending.unlink(missing_ok=True)
    pending.symlink_to(generation.name)
    os.replace(pending, root / "current")


def active_generation(root):
    current = root / "current"
    try:
        return (current.parent / os.readlink(current)).resolve()
    except OSError:
        return None


def unit_properties(unit, properties, run, **options):
    output = run("systemctl", "show", f"--property={properties}", unit, **options).stdout.decode()
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def ready(generation, units, run, *, restarts=None):
    """Require live, stable processes and their local TCP listeners within 30s."""
    listeners = json.loads((generation / "listeners.json").read_text())
    enabled = enabled_units(json.loads((generation / "activation.json").read_text()))
    units = [unit for unit in units if unit in enabled]
    if not units:
        return
    deadline = time.monotonic() + 30
    stable_since, previous = None, None
    pending = []
    while time.monotonic() < deadline:
        processes = []
        pending.clear()
        for unit in units:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                pending.append(f"{unit}: readiness deadline reached")
                break
            state = unit_properties(unit, "ActiveState,MainPID,NRestarts,Result,ExecMainStatus", run, timeout=remaining)
            baseline = (restarts or {}).get(unit, 0)
            if state.get("ActiveState") == "failed" or int(state.get("NRestarts", 0)) > baseline:
                raise ValueError(f"{unit} failed during policy activation: "
                                 f"result={state.get('Result')}, exit={state.get('ExecMainStatus')}")
            elif state.get("ActiveState") != "active" or state.get("MainPID", "0") == "0":
                pending.append(
                    f"{unit}: state={state.get('ActiveState', 'unknown')}, MainPID={state.get('MainPID', '0')}"
                )
            processes.append(state.get("MainPID"))
            for address, port in listeners[unit]:
                address = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(address, address)
                try:
                    with socket.create_connection((address, port), timeout=min(0.2, max(0.001, deadline - time.monotonic()))):
                        pass
                except OSError as error:
                    pending.append(f"{unit} [{address}]:{port}: {error}")
        now = time.monotonic()
        if not pending:
            if stable_since is None or processes != previous:
                stable_since = now
            elif now - stable_since >= 2:
                return
        else:
            stable_since = None
        previous = processes
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    detail = "; ".join(pending) or "service processes did not remain stable for 2 seconds"
    raise ValueError(f"Policy services did not become locally ready within 30 seconds: {detail}")


@contextmanager
def recovery_step(primary):
    """Attempt every recovery step while retaining the initial failure."""
    try:
        yield
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        primary.add_note("Restoring previous policy: " + ipv6.error_summary(error))


def unit_state(unit):
    return command("systemctl", "show", "--property=ActiveState", "--value", unit).stdout.decode().strip()


def unit_snapshot(unit):
    state = unit_properties(unit, "ActiveState,MainPID,NRestarts", command)
    return state.get("ActiveState", "unknown"), state.get("MainPID", "0"), int(state.get("NRestarts", 0))


def stop_proxy(root):
    command("systemctl", "stop", PROXY)
    reset = command("systemctl", "reset-failed", PROXY, check=False)
    # systemd can unload a cleanly stopped unit before reset-failed reaches it.
    if reset.returncode and (unit_state(PROXY) != "inactive" or
            command("systemctl", "show", "-p", "Result", "--value", PROXY).stdout.strip() != b"success"):
        reset.check_returncode()
    (root / "active-underlay.json").unlink(missing_ok=True)


def disconnect_runtime(root, *, veto_mode="lock"):
    if veto_mode is not None:
        boot_veto.sync_if_managed(root, veto_mode)
    command("mullvad", "lockdown-mode", "set", "on")
    stop_proxy(root)
    command("systemctl", "stop", CONNECT)
    command("mullvad", "disconnect")


def wait_dns(generation, *, started=False):
    baseline = 0 if started else unit_snapshot(DNS)[2]
    ready(generation, [DNS], command, restarts={DNS: baseline})


def reconcile_runtime(root, *, mode=None, restart_proxy=False, reconnect=False, bootstrap=False, dns_ready=False,
                      update_veto=True, tailscale=None, tailscale_interface=None, dns_port=None):
    """Converge the tunnel and its credential binding while holding the policy lock."""
    intent = root / "intent.json"
    if mode is not None or not intent.exists():
        policy_state.save(intent, {"connected": mode != "disconnect"})
    if not policy_state.connected(root):
        disconnect_runtime(root)
        return False, {}

    observed = policy_state.read(underlay.STATE)
    bound = root / "active-underlay.json"
    wanted = observed is not None and (root / "current/provider.json").is_file()
    state, main_pid, n_restarts = unit_snapshot(PROXY)
    replace = (restart_proxy or state not in {"active", "reloading"} or main_pid == "0"
               or policy_state.read(bound) != observed)
    if not wanted or (replace and state != "inactive"):
        stop_proxy(root)
    restart_tunnel = mode == "connect" or reconnect
    if restart_tunnel or ipv6.tunnel_state() == "disconnected":
        command("mullvad", "lockdown-mode", "set", "on")
        command("systemctl", "restart" if restart_tunnel else "start", CONNECT)
    if wanted and replace:
        if not bootstrap and not dns_ready:
            command("systemctl", "start", DNS)
            wait_dns(root / "current")
        # LoadCredential must use the binding chosen for this start.
        policy_state.save(bound, observed)
        try:
            # On a policy unit restart the proxy's start job is ordered after
            # this bootstrap job. The watcher also reconciles at startup.
            options = ["--no-block"] if bootstrap else []
            command("systemctl", *options, "start", PROXY)
        except (OSError, subprocess.SubprocessError):
            stop_proxy(root)
            raise
    if not bootstrap and update_veto:
        if wanted:
            boot_veto.reconcile_if_managed(
                root,
                tailscale=tailscale,
                tailscale_interface=tailscale_interface,
                dns_port=dns_port,
                underlay_path=underlay.STATE,
                require_protect=True,
            )
        else:
            boot_veto.sync_if_managed(root, "lock", tailscale=tailscale, tailscale_interface=tailscale_interface)
    baseline = 0 if replace else n_restarts
    return wanted, {PROXY: baseline} if wanted else {}


def activate(args, stage, consumers):
    root = args.root
    previous = (root / "current").resolve(strict=True)
    if previous.parent != root or not previous.name.startswith("generation-"):
        raise ValueError("unexpected active generation")
    before = json.loads((previous / "activation.json").read_text())
    after = json.loads((stage / "activation.json").read_text())
    if set(after) != set(consumers):
        raise ValueError("generation does not match the declared policy consumers")
    family_change = args.action == "ipv6"
    changed, start, restore = [], [], []
    before_enabled, after_enabled = enabled_units(before), enabled_units(after)
    for unit in sorted(after.keys() - {PROXY}):
        state = unit_state(unit)
        expected_state = "active" if unit in after_enabled else "inactive"
        if before.get(unit) == after[unit] and state == expected_state and not family_change:
            continue
        changed.append(unit)
        running = state in {"active", "reloading", "activating", "failed"}
        if unit in before_enabled and (running or family_change):
            restore.append(unit)
        if unit in after_enabled:
            start.append(unit)

    proxy_changed = family_change or before.get(PROXY) != after[PROXY]
    tailscale = getattr(args, "tailscale", None)
    tailscale_interface = getattr(args, "tailscale_interface", None)
    dns_port = getattr(args, "front_port", None)

    def switch():
        if changed:
            command("systemctl", "stop", *changed)
            command("systemctl", "reset-failed", *changed)
        publish(root, stage)
        if start:
            command("systemctl", "start", *start)
        if DNS in after_enabled:
            wait_dns(stage, started=DNS in start)
        proxy, restarts = reconcile_runtime(root, restart_proxy=proxy_changed, reconnect=family_change,
                                            update_veto=False, dns_ready=True)
        if proxy:
            ready(stage, [PROXY], command, restarts=restarts)
        if not family_change:
            if proxy:
                boot_veto.reconcile_if_managed(
                    root,
                    tailscale=tailscale,
                    tailscale_interface=tailscale_interface,
                    dns_port=dns_port,
                    underlay_path=underlay.STATE,
                    require_protect=True,
                )
            else:
                boot_veto.sync_if_managed(root, "lock", tailscale=tailscale, tailscale_interface=tailscale_interface)
        return proxy

    try:
        if family_change:
            ipv6.transition(root, args.mode, lambda: disconnect_runtime(root, veto_mode=None), switch, args.tailscale)
        else:
            switch()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        if changed:
            with recovery_step(error):
                command("systemctl", "stop", *changed)
            with recovery_step(error):
                command("systemctl", "reset-failed", *changed)
        with recovery_step(error):
            publish(root, previous)
        if restore:
            with recovery_step(error):
                command("systemctl", "start", *restore)
        with recovery_step(error):
            if DNS in restore or (DNS in before_enabled and DNS not in changed):
                wait_dns(previous, started=DNS in restore)
            proxy, restarts = reconcile_runtime(root, restart_proxy=proxy_changed, reconnect=family_change,
                                                update_veto=False, dns_ready=True)
            if proxy:
                ready(previous, [PROXY], command, restarts=restarts)
            if family_change or not proxy:
                boot_veto.sync_if_managed(root, "lock", tailscale=tailscale, tailscale_interface=tailscale_interface)
            else:
                boot_veto.reconcile_if_managed(
                    root,
                    tailscale=tailscale,
                    tailscale_interface=tailscale_interface,
                    dns_port=dns_port,
                    underlay_path=underlay.STATE,
                    require_protect=False,
                )
        raise
    return previous


def copy_input(source, destination, *, follow_symlinks=False):
    flags = os.O_RDONLY | os.O_NONBLOCK
    fd = os.open(source, flags if follow_symlinks else flags | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as reader:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("policy inputs must be regular files")
        with open(destination, "xb") as writer:
            shutil.copyfileobj(reader, writer)
            os.fchmod(writer.fileno(), 0o444)


def stage_inputs(args, inputs):
    # Only the bind mounts in the preparation unit bypass the 0700 parent.
    inputs.mkdir()
    files = {name: getattr(args, field) for field, name in PRIVATE_FILES.items()}
    files["chain.json"] = args.provider.with_name("chain.json")
    for name, source in files.items():
        if source is not None and source.exists():
            copy_input(source, inputs / name, follow_symlinks=True)
    for source, name in ((args.fragments, "route.d"), (args.connections, "connection.d")):
        if source is None:
            continue
        destination = inputs / name
        destination.mkdir()
        if source.exists():
            for entry in source.iterdir():
                if entry.suffix not in {".json", ".jsonc"}:
                    continue
                target = destination / entry.name
                if entry.is_symlink():
                    # Resolve fragment links inside the validation sandbox.
                    target.symlink_to(entry.readlink())
                elif entry.is_file():
                    copy_input(entry, target)
        destination.chmod(0o555)
    inputs.chmod(0o555)


def validation_diagnostic(error):
    # A sandbox traceback can include source lines and private configuration.
    # Keep the final diagnostic and redact credential values and terminal escapes.
    text = (error.stderr or error.stdout or b"").decode(errors="replace")
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith(" ")]
    if not lines:
        return "No validator diagnostics available"
    line = lines[-1][:2048]
    line = re.sub(r'(?i)\b(password|passwd|secret|token|uuid|private[_-]?key|authorization|bearer)\b.*',
                  r"\1 [redacted]", line)
    line = re.sub(r"\w+://\S+", "[redacted URL]", line)
    return "".join(c for c in line if c.isprintable())


def validate_candidate(args, stage):
    gid = grp.getgrnam(args.group).gr_gid
    with tempfile.TemporaryDirectory(prefix=".prepare-", dir=args.root) as temporary:
        private = Path(temporary)
        os.chown(private, 0, 0)
        stage_inputs(args, private / "inputs")
        output = private / "output"
        output.mkdir()
        output.chmod(0o777)
        try:
            command(args.prepare_command, private, "--config", args.config,
                    *(["--ipv4-only"] if args.ipv4_only else []), timeout=310)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            fd = os.open(args.root / "last-prepare.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as log:
                os.fchmod(fd, 0o600)
                log.write((error.stdout or b"") + (error.stderr or b""))
            if args.action != "bootstrap":
                print(validation_diagnostic(error), file=sys.stderr)
            raise ValueError("Candidate validation failed; inspect the protected last-prepare.log") from error
        # The transient unit and its processes have exited. Never promote a link
        # or operate on an inode that has another name outside this generation.
        for path in output.iterdir():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("generated policy must contain regular, single-link files")
            os.chown(path, 0, gid)
            path.chmod(0o600 if path.name == "provider.json" else 0o640)
            path.rename(stage / path.name)
        os.chown(stage, 0, gid)
        stage.chmod(0o750)


def rule_lines(summary, detail=False):
    for item in summary["rules"]:
        match = " " + item["match"] if detail and item.get("match") else ""
        yield f"{item['rule']} -> {item['outbound']}{match}"
    yield f"{summary['final_source']} -> {summary['final']}"


def show_policy(args, stage, previous=None):
    summary = json.loads((stage / "summary.json").read_text())
    print(("Validated " if args.action == "check" else "Applied ") + summary["generation"])
    active = policy_state.read((previous or args.root / "current") / "summary.json")
    view = summary["connection"] if args.sing_box else summary
    for item in view["files"]:
        print(f"  {item['file']} ({item['source']})")
    for line in rule_lines(view):
        print("  " + line)
    if active:
        views = [("DNS", active, summary)]
        if args.sing_box:
            views.append(("Connection", active.get("connection", active), view))
        for label, before, after in views:
            changes = [line for line in difflib.ndiff(list(rule_lines(before, True)), list(rule_lines(after, True)))
                       if line.startswith(("- ", "+ "))]
            if changes:
                print(label + " changes")
                print("\n".join(changes))


def parse_arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["bootstrap", "check", "apply", "prepare", "ipv6", "initialize",
                                          "reconcile", "reconcile-runtime", "reconcile-veto", "lockdown", "refresh-status"])
    parser.add_argument("mode", nargs="?")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--stage", type=Path)
    parser.add_argument("--ipv4-only", action="store_true")
    args = parser.parse_args()
    if args.action == "ipv6":
        args.mode = args.mode or "status"
        if args.mode not in {*ipv6.MODE_TEXT, "status"}:
            parser.error("ipv6 expects on, underlay, off or status")
    elif args.action == "lockdown":
        if args.mode not in {"connect", "disconnect"}:
            parser.error("lockdown expects connect or disconnect")
    elif args.mode is not None:
        parser.error(f"{args.action} takes no mode")
    if args.action == "prepare":
        if os.geteuid() == 0 or args.stage is None:
            parser.error("prepare requires an unprivileged sandbox and an output directory")
    elif os.geteuid() != 0:
        parser.exit(1, "Network policy operations require root\n")
    config = json.loads(args.config.read_text())
    for field in ("root", "policy", "base", "fragments", "connections", *PRIVATE_FILES):
        if config[field] is not None:
            config[field] = (Path("/inputs") / PRIVATE_FILES[field] if args.action == "prepare" and field in PRIVATE_FILES
                             else Path(config[field]))
    return argparse.Namespace(**vars(args), **config)


def main():
    args = parse_arguments()
    if args.action == "prepare":
        try:
            prepare(args, args.stage)
        except (ValueError, subprocess.CalledProcessError) as error:
            failed = error.__cause__ or error
            if isinstance(failed, subprocess.CalledProcessError):
                sys.stderr.buffer.write((failed.stderr or failed.stdout or b"") + b"\n")
                print(validation_diagnostic(failed), file=sys.stderr)
            else:
                print(str(error), file=sys.stderr)
            return 1
        return 0
    if args.action == "refresh-status":
        return int(not public_status.refresh(args.root, tailscale=args.tailscale, clash_port=args.clash_port))
    lock_path = args.root / ".lock"
    phase = args.action
    consumers = SERVICE_FILES
    def show_ipv6_status():
        manifest = policy_state.read(args.root / "current/activation.json")
        enabled = enabled_units(manifest) if manifest is not None else consumers
        return ipv6.status(args.root, [unit for unit in consumers if unit in enabled], args.tailscale)
    try:
        if args.action == "ipv6" and args.mode == "status":
            return show_ipv6_status()
        if args.action == "ipv6" and args.mode == "underlay" and not args.tailscale:
            raise ValueError("underlay mode requires Tailscale")
        if args.action in {"initialize", "reconcile", "reconcile-runtime", "reconcile-veto", "lockdown"}:
            with policy_state.locked(lock_path):
                if args.action == "initialize":
                    ipv6.initialize(args.root)
                elif args.action == "reconcile":
                    ipv6.reconcile(args.root)
                elif args.action == "reconcile-veto":
                    boot_veto.reconcile_if_managed(
                        args.root,
                        tailscale=getattr(args, "tailscale", None),
                        tailscale_interface=getattr(args, "tailscale_interface", None),
                        dns_port=getattr(args, "front_port", None),
                        underlay_path=underlay.STATE,
                        require_protect=False,
                    )
                else:
                    reconcile_runtime(
                        args.root,
                        mode=args.mode,
                        tailscale=getattr(args, "tailscale", None),
                        tailscale_interface=getattr(args, "tailscale_interface", None),
                        dns_port=getattr(args, "front_port", None),
                    )
            return 0

        for attempt in range(VALIDATION_ATTEMPTS):
            phase = "candidate validation"
            expected_generation = active_generation(args.root)
            args.ipv4_only = args.mode != "on" if args.action == "ipv6" else ipv6.ipv4_only(args.root)
            stage = Path(tempfile.mkdtemp(prefix="generation-", dir=args.root))
            try:
                validate_candidate(args, stage)
                failure = policy_state.read(args.root / "last-error.json")
                if failure and failure.get("phase") == "candidate validation":
                    policy_state.save(args.root / "last-error.json", failure | {"resolved": True})
                if args.action == "check":
                    show_policy(args, stage)
                    return 0
                with policy_state.locked(lock_path):
                    if active_generation(args.root) != expected_generation:
                        if attempt + 1 == VALIDATION_ATTEMPTS:
                            raise ValueError("active policy generation changed during validation; retry the operation")
                        continue
                    if args.action != "ipv6" and args.ipv4_only != ipv6.ipv4_only(args.root):
                        if attempt + 1 == VALIDATION_ATTEMPTS:
                            raise ValueError("address family changed again during validation; retry the operation")
                        continue
                    phase = "policy activation"
                    if args.action == "bootstrap":
                        ensure_credentials(args.root, grp.getgrnam(args.group).gr_gid, args.clash_secret)
                        current = args.root / "current"
                        previous = current.resolve(strict=True) if current.is_symlink() else None
                        publish(args.root, stage)
                        boot_veto.sync_if_managed(
                            args.root,
                            "lock",
                            tailscale=getattr(args, "tailscale", None),
                            tailscale_interface=getattr(args, "tailscale_interface", None),
                        )
                        try:
                            # Both services are ordered after this oneshot. Waiting for
                            # their jobs here would deadlock the boot transaction.
                            command("systemctl", "--no-block", "start", DNS)
                            reconcile_runtime(args.root, bootstrap=True)
                        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                            if previous is None:
                                current.unlink()
                            else:
                                publish(args.root, previous)
                            raise
                    else:
                        previous = activate(args, stage, consumers)
                    applied, stage = stage, None
                    if failure and failure.get("phase") == "policy activation":
                        policy_state.save(args.root / "last-error.json", failure | {"resolved": True})
                    if args.action != "ipv6":
                        show_policy(args, applied, previous)
                    if previous is not None:
                        shutil.rmtree(previous)
                    if args.action == "ipv6":
                        return show_ipv6_status()
                    return 0
            finally:
                if stage is not None and (args.root / "current").resolve() != stage:
                    shutil.rmtree(stage)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        ipv6.record_failure(args.root, phase, error)
        print(f"{phase}: {ipv6.error_summary(error)}; details: {args.root / 'last-error.log'}", file=sys.stderr)
        return 1
    finally:
        public_status.refresh(args.root, tailscale=getattr(args, "tailscale", None),
                              clash_port=getattr(args, "clash_port", None))


if __name__ == "__main__":
    raise SystemExit(main())
